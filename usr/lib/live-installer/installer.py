from glob import glob
import gzip
import os
import re
import shutil
import subprocess
import time
import gettext
import apt
import parted
import partitioning
from functools import cmp_to_key

gettext.install("live-installer", "/usr/share/locale")

# Name of the encrypted root device (/dev/mapper/cryptroot)
LUKS_NAME = "cryptroot"

def get_process_output(command):
    ''' Output of a shell command, stderr included. Bytes that are not valid UTF-8 are replaced, and "" is returned if the command cannot be run '''
    try:
        result = subprocess.run(command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return result.stdout.decode("utf-8", errors="replace").rstrip("\n")
    except Exception as detail:
        print("Could not run %s: %s" % (command, detail))
        return ""

class InstallerEngine:
    ''' This is central to the live installer '''

    swapfile_created = False
    resume_arguments = []
    online_packages = []

    def __init__(self, setup):
        self.setup = setup
        if self.setup.is_mint:
            self.casper = "/cdrom/casper"
            self.pool = "/cdrom/pool"
            self.manifest = "/cdrom/casper/filesystem.manifest"
            self.grub_adjustment_script = "/usr/share/ubuntu-system-adjustments/systemd/adjust-grub-title"
        else:
            self.casper = "/run/live/medium/live"
            self.pool = "/run/live/medium/pool"
            self.manifest = "/run/live/medium/live/filesystem.packages"
            self.grub_adjustment_script = "/usr/share/debian-system-adjustments/systemd/adjust-grub-title"

    def set_progress_hook(self, progresshook):
        ''' Set a callback to be called on progress updates '''
        ''' i.e. def my_callback(progress_type, message, current_progress, total) '''
        ''' Where progress_type is any off PROGRESS_START, PROGRESS_UPDATE, PROGRESS_COMPLETE, PROGRESS_ERROR '''
        self.update_progress = progresshook

    def set_error_hook(self, errorhook):
        ''' Set a callback to be called on errors '''
        self.set_critical_error = errorhook

    def setup_user(self):
        print(" --> Adding new user")
        options = []
        if self.setup.ecryptfs:
            # ecryptfs looks for the /sys mount point in /etc/mtab.. which doesn't exist during the installation.
            # it defaults to /sys anyway, so we just need to create an empty /etc/mtab file at this stage.
            self.do_run_in_chroot('touch /etc/mtab')
            self.do_run_in_chroot('modprobe ecryptfs')
            options += ["--encrypt-home"]
        if self.setup.oem_mode:
            # Use a different UID for internal oem user, so that the final user can use FIRST_UID (1000).
            options += ["--firstuid", "2000"]
        adduser_command = ["chroot", "/target/", "adduser", "--disabled-password"]
        adduser_command += options
        adduser_command += ["--gecos", self.setup.real_name, self.setup.username]
        print(adduser_command)
        subprocess.run(adduser_command)
        for group in 'adm audio bluetooth cdrom dialout dip fax floppy fuse lpadmin netdev plugdev powerdev sambashare scanner sudo tape users vboxusers video'.split():
            self.do_run_in_chroot("adduser {user} {group}".format(user=self.setup.username, group=group))

        fp = open("/target/dev/shm/.passwd", "w")
        fp.write(self.setup.username +  ":" + self.setup.password1 + "\n")
        fp.close()
        try:
            if self.do_run_in_chroot("chpasswd < /dev/shm/.passwd") != 0:
                raise Exception(_("The password could not be set. The installation will stop."))
        finally:
            os.system("rm -f /target/dev/shm/.passwd")

        # Set autologin
        if self.setup.oem_mode:
            os.system("cp /usr/share/live-installer/lightdm-oem-config.conf /target/etc/lightdm/lightdm.conf.d/90-oem-config.conf")
        elif self.setup.autologin:
            self.do_run_in_chroot(r"sed -i -r 's/^#?(autologin-user)\s*=.*/\1={user}/' /etc/lightdm/lightdm.conf".format(user=self.setup.username))

        # In OEM mode, set the GTK themes (since oem_config will run without a settings daemon)
        if self.setup.oem_mode:
            self.do_run_in_chroot("mkdir -p /home/oem/.config/gtk-3.0")
            self.do_run_in_chroot("echo '[Settings]' > /home/oem/.config/gtk-3.0/settings.ini")
            self.do_run_in_chroot("echo 'gtk-theme-name=Mint-Y-Aqua' >> /home/oem/.config/gtk-3.0/settings.ini")
            self.do_run_in_chroot("echo 'gtk-icon-theme-name=Mint-Y-Sand' >> /home/oem/.config/gtk-3.0/settings.ini")
            self.do_run_in_chroot("mkdir -p /root/.config/gtk-3.0")
            self.do_run_in_chroot("cp /home/oem/.config/gtk-3.0/settings.ini /root/.config/gtk-3.0/")

    def setup_hostname(self):
        print(" --> Writing hostname")
        hostnamefh = open("/target/etc/hostname", "w")
        hostnamefh.write("%s\n" % self.setup.hostname)
        hostnamefh.close()
        hostsfh = open("/target/etc/hosts", "w")
        hostsfh.write("127.0.0.1\tlocalhost\n")
        hostsfh.write("127.0.1.1\t%s\n" % self.setup.hostname)
        hostsfh.write("# The following lines are desirable for IPv6 capable hosts\n")
        hostsfh.write("::1     localhost ip6-localhost ip6-loopback\n")
        hostsfh.write("fe00::0 ip6-localnet\n")
        hostsfh.write("ff00::0 ip6-mcastprefix\n")
        hostsfh.write("ff02::1 ip6-allnodes\n")
        hostsfh.write("ff02::2 ip6-allrouters\n")
        hostsfh.write("ff02::3 ip6-allhosts\n")
        hostsfh.close()

    def copy_network_config(self):
        if self.setup.oem_mode:
            return
        print(" --> Copying network connections")
        sources = [("/etc/NetworkManager/system-connections", "*"), ("/etc/netplan", "90-NM-*")]
        for directory, pattern in sources:
            target_directory = "/target" + directory
            if not os.path.isdir(target_directory):
                continue
            for source in glob(os.path.join(directory, pattern)):
                target = os.path.join(target_directory, os.path.basename(source))
                if os.path.isfile(source) and not os.path.exists(target):
                    try:
                        # copy2 keeps the permissions: these files contain passwords
                        shutil.copy2(source, target)
                    except Exception as e:
                        print("Failed to copy %s: %s" % (source, e))

    def copy_bluetooth_config(self):
        if self.setup.oem_mode:
            return
        source = "/var/lib/bluetooth"
        if not os.path.isdir(source):
            return
        print(" --> Copying Bluetooth pairings")
        try:
            # copytree keeps the permissions: these files contain pairing keys
            shutil.copytree(source, "/target" + source, dirs_exist_ok=True)
        except Exception as e:
            print("Failed to copy %s: %s" % (source, e))

    def copy_logs(self):
        print(" --> Copying the installation logs")
        target_directory = "/target/var/log/installer"
        logs = {
            "/var/log/live-installer.log": "live-installer.log",
            "/var/log/live-installer-grub-output.log": "grub-output.log",
            os.path.join(os.path.dirname(self.casper), ".disk/info"): "media-info",
        }
        try:
            os.makedirs(target_directory, exist_ok=True)
            for source, name in logs.items():
                if os.path.isfile(source):
                    target = os.path.join(target_directory, name)
                    shutil.copyfile(source, target)
                    # Like other logs: readable by administrators only
                    os.chmod(target, 0o640)
                    shutil.chown(target, group="adm")
        except Exception as e:
            print("Failed to copy the logs: %s" % e)

    def write_initial_status(self):
        # Used by mintinstall and mintbackup to tell the packages installed afterwards
        print(" --> Saving the initial package status")
        try:
            os.makedirs("/target/var/log/installer", exist_ok=True)
            with open("/target/var/lib/dpkg/status", "rb") as status:
                with gzip.open("/target/var/log/installer/initial-status.gz", "wb") as status_gz:
                    shutil.copyfileobj(status, status_gz)
        except Exception as e:
            print("Failed to save the initial package status: %s" % e)

    def write_choices(self, name):
        print(" --> Writing the installation choices")
        try:
            setup = self.setup
            lines = ["Language: %s" % setup.language,
                     "Timezone: %s" % setup.timezone,
                     "Keyboard model: %s (%s)" % (setup.keyboard_model_description, setup.keyboard_model),
                     "Keyboard layout: %s (%s)" % (setup.keyboard_layout_description, setup.keyboard_layout),
                     "Keyboard variant: %s (%s)" % (setup.keyboard_variant_description, setup.keyboard_variant),
                     "",
                     "Real name: %s" % setup.real_name,
                     "Username: %s" % setup.username,
                     "Automatic login: %s" % setup.autologin,
                     "Home encryption: %s" % setup.ecryptfs,
                     "Computer's name: %s" % setup.hostname,
                     ""]
            if not setup.oem_config:
                if setup.skip_mount:
                    lines.append("Installation type: custom, using the filesystems already mounted at /target")
                elif setup.automated:
                    lines.append("Installation type: automated, on %s (%s)" % (setup.disk, setup.diskname))
                    lines.append("Disk encryption: %s" % setup.luks)
                else:
                    lines.append("Installation type: manual partitioning")
                    for partition in setup.partitions:
                        if partition.keep_subvolumes:
                            lines.append("Replace the @ subvolume of %s and keep the other subvolumes" % partition.path)
                        elif partition.format_as:
                            lines.append("Format %s as %s" % (partition.path, partition.format_as))
                    for partition in setup.partitions:
                        if partition.mount_as:
                            lines.append("Mount %s as %s" % (partition.path, partition.mount_as))
                lines.append("Boot mode: %s" % ("UEFI" if setup.gptonefi else "BIOS"))
                lines.append("Bootloader: %s" % (setup.grub_device or "not installed"))
                if self.swapfile_created:
                    lines.append("Swapfile: %d MB" % (os.path.getsize("/target/swapfile") // (1024 * 1024)))
                else:
                    lines.append("Swapfile: none")
                if self.resume_arguments:
                    lines.append("Hibernation: %s" % " ".join(self.resume_arguments))
                lines.append("")
            lines.append("Packages installed from the network:")
            if self.online_packages:
                lines.extend("  " + package for package in self.online_packages)
            else:
                lines.append("  none")
            os.makedirs("/target/var/log/installer", exist_ok=True)
            path = "/target/var/log/installer/" + name
            with open(path, "w", encoding="utf-8") as fd:
                fd.write("\n".join(lines) + "\n")
            os.chmod(path, 0o640)
            shutil.chown(path, group="adm")
        except Exception as e:
            print("Failed to write the installation choices: %s" % e)

    def setup_locale(self):
        print(" --> Setting the locale")
        os.system("echo \"%s.UTF-8 UTF-8\" >> /target/etc/locale.gen" % self.setup.language)
        self.do_run_in_chroot("locale-gen")
        os.system("echo \"\" > /target/etc/default/locale")
        self.do_run_in_chroot("update-locale LANG=\"%s.UTF-8\"" % self.setup.language)
        self.do_run_in_chroot("update-locale LANG=%s.UTF-8" % self.setup.language)

    def setup_timezone(self):
        print(" --> Setting the timezone")
        os.system("echo \"%s\" > /target/etc/timezone" % self.setup.timezone)
        os.system("rm -f /target/etc/localtime")
        os.system("ln -s /usr/share/zoneinfo/%s /target/etc/localtime" % self.setup.timezone)

    def get_language_packages(self):
        # The packages of the chosen language with the package they depend on, from the mintlocale table
        language, _separator, country = self.setup.language.partition("_")
        country = country.split("@")[0].lower()
        packages = []
        try:
            with open("/usr/share/linuxmint/mintlocale/language_packs", "r", encoding="utf-8") as fd:
                for line in fd:
                    columns = line.strip().split(":")
                    if len(columns) != 4 or columns[1] not in ("", language):
                        continue
                    dependency, package = columns[2], columns[3]
                    names = [package + "LANG", package + "LANG-COUNTRY"] if package.endswith("-") else [package]
                    if package.endswith("-") and language == "zh":
                        # The packages of Chinese are also named after the script, as in check-language-support
                        if country in ("cn", "sg"):
                            names.append(package + "zh-hans")
                        else:
                            names.append(package + "zh-hant")
                    for name in names:
                        name = name.replace("LANG", language).replace("COUNTRY", country)
                        if name in ("hunspell-de-de", "hunspell-de-at", "hunspell-de-ch"):
                            # hunspell-de-xx-frami is preferred instead, and conflicts with it
                            continue
                        packages.append((name, dependency))
        except OSError as e:
            print("Could not read the mintlocale language packs: %s" % e)
        return packages

    def keep_language_packages(self, packages):
        removable = set(packages)
        keep = {name for name, dependency in self.get_language_packages() if name in removable}
        to_scan = set(keep)
        while to_scan:
            output = subprocess.getoutput("dpkg-query -W -f='${Pre-Depends},${Depends},${Recommends}\\n' %s 2>/dev/null" % " ".join(to_scan))
            to_scan = set()
            for alternatives in output.replace("\n", ",").split(","):
                for alternative in alternatives.split("|"):
                    name = re.split(r"[ (:]", alternative.strip())[0]
                    if name in removable and name not in keep:
                        keep.add(name)
                        to_scan.add(name)
        return [pkg for pkg in packages if pkg not in keep]

    def setup_localization(self):
        print(" --> Localizing packages")
        if self.setup.oem_mode:
            # Copy the l10n pkgs from the ISO to the target so oem-config can install from it later on.
            os.system("mkdir -p /target/oem/l10n_pkgs")
            l10ns = subprocess.getoutput(f"find {self.pool} | grep 'l10n-\\|hunspell-\\|firefox-locale-\\|thunderbird-locale-'")
            for l10n in l10ns.split("\n"):
                os.system(f"cp {l10n} /target/oem/l10n_pkgs/")
        elif self.setup.language != "en_US":
            os.system("mkdir -p /target/debs")
            language_code = self.setup.language
            if "_" in self.setup.language:
                language_code = self.setup.language.split("_")[0]
            if self.setup.oem_config:
                l10ns = subprocess.getoutput("find /oem/l10n_pkgs | grep 'l10n-%s\\|hunspell-%s\\|firefox-locale-%s\\|thunderbird-locale-%s'" % ((language_code,) * 4))
            else:
                l10ns = subprocess.getoutput(f"find {self.pool} | grep 'l10n-%s\\|hunspell-%s\\|firefox-locale-%s\\|thunderbird-locale-%s'" % ((language_code,) * 4))
            for l10n in l10ns.split("\n"):
                os.system("cp %s /target/debs/" % l10n)
            self.do_run_in_chroot("dpkg -i /debs/*")
            os.system("rm -rf /target/debs")

    def install_language_support(self):
        print(" --> Installing language support")
        if self.setup.oem_mode or self.setup.language == "en_US":
            return
        try:
            # Without a network connection nothing is installed and the installation carries on.
            # A connection without working DNS would keep apt waiting for minutes: give up after a minute.
            if os.waitstatus_to_exitcode(self.do_run_in_chroot("timeout 60 apt-get update")) == 124:
                print("    Language support installation timed out")
                return
            cache = apt.Cache(rootdir="/target")
            packages = []
            for name, dependency in self.get_language_packages():
                if name not in cache or cache[name].is_installed or name in packages:
                    continue
                # The translations of an application are only installed with the application
                if dependency != "" and (dependency not in cache or not cache[dependency].is_installed):
                    continue
                packages.append(name)
            if not packages:
                print("    No language packages to install")
                return
            print("    Installing %s" % " ".join(packages))
            installed_before = {package.name for package in cache if package.is_installed}
            if self.do_run_in_chroot("DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends %s" % " ".join(packages)) != 0:
                print("    The language packages could not be installed")
            # The packages we asked for, and the ones apt added to them
            cache = apt.Cache(rootdir="/target")
            names = set(packages) | {package.name for package in cache if package.is_installed and package.name not in installed_before}
            self.online_packages = []
            for name in sorted(names):
                if cache[name].is_installed:
                    self.online_packages.append("%s %s" % (name, cache[name].installed.version))
                else:
                    self.online_packages.append("%s [Failed]" % name)
        except Exception as e:
            print("    Language support could not be installed: %s" % e)

    def setup_keyboard(self):
        print(" --> Setting the keyboard")
        consolefh = open("/target/etc/default/console-setup", "r")
        newconsolefh = open("/target/etc/default/console-setup.new", "w")
        for line in consolefh:
            line = line.rstrip("\r\n")
            if(line.startswith("XKBMODEL=")):
                newconsolefh.write("XKBMODEL=\"%s\"\n" % self.setup.keyboard_model)
            elif(line.startswith("XKBLAYOUT=")):
                newconsolefh.write("XKBLAYOUT=\"%s\"\n" % self.setup.keyboard_layout)
            elif(line.startswith("XKBVARIANT=") and self.setup.keyboard_variant is not None and self.setup.keyboard_variant != ""):
                newconsolefh.write("XKBVARIANT=\"%s\"\n" % self.setup.keyboard_variant)
            else:
                newconsolefh.write("%s\n" % line)
        consolefh.close()
        newconsolefh.close()
        self.do_run_in_chroot("rm /etc/default/console-setup")
        self.do_run_in_chroot("mv /etc/default/console-setup.new /etc/default/console-setup")

        consolefh = open("/target/etc/default/keyboard", "r")
        newconsolefh = open("/target/etc/default/keyboard.new", "w")
        for line in consolefh:
            line = line.rstrip("\r\n")
            if(line.startswith("XKBMODEL=")):
                newconsolefh.write("XKBMODEL=\"%s\"\n" % self.setup.keyboard_model)
            elif(line.startswith("XKBLAYOUT=")):
                newconsolefh.write("XKBLAYOUT=\"%s\"\n" % self.setup.keyboard_layout)
            elif(line.startswith("XKBVARIANT=") and self.setup.keyboard_variant is not None and self.setup.keyboard_variant != ""):
                newconsolefh.write("XKBVARIANT=\"%s\"\n" % self.setup.keyboard_variant)
            elif(line.startswith("XKBOPTIONS=")):
                newconsolefh.write("XKBOPTIONS=grp:win_space_toggle")
            else:
                newconsolefh.write("%s\n" % line)
        consolefh.close()
        newconsolefh.close()
        self.do_run_in_chroot("rm /etc/default/keyboard")
        self.do_run_in_chroot("mv /etc/default/keyboard.new /etc/default/keyboard")

        # Regenerate the cached console keymap (/etc/console-setup/cached_*).
        self.do_run_in_chroot("setupcon --save-only")

    def clean_apt(self):
        print(" --> Cleaning APT")
        os.system("chroot /target/ /bin/sh -c \"dpkg --configure -a\"")
        self.do_run_in_chroot("sed -i 's/^deb cdrom/#deb cdrom/' /etc/apt/sources.list")
        self.do_run_in_chroot("apt-get -y --force-yes autoremove")

    def perform_oem_config(self):
        print(" --> Performing OEM config")

        # Setup a /target -> / link, this is so we can reuse code used for the live installation.
        os.system("ln -s / /target")

        self.update_progress(10, False, False, _("Adding new user to the system"))
        self.setup_user()

        self.update_progress(20, False, False, _("Setting hostname"))
        self.setup_hostname()

        self.update_progress(30, False, False, _("Setting locale"))
        self.setup_locale()

        self.update_progress(40, False, False, _("Setting timezone"))
        self.setup_timezone()

        self.update_progress(50, False, False, _("Localizing packages"))
        self.setup_localization()

        self.update_progress(55, False, False, _("Installing language support..."))
        self.install_language_support()

        self.update_progress(60, False, False, _("Setting keyboard options"))
        self.setup_keyboard()

        self.update_progress(70, True, False, _("Cleaning APT"))
        self.clean_apt()

        # OEM Config cleanup
        print(" --> Cleaning up OEM config")
        self.update_progress(80, True, False, _("Cleaning OEM configuration"))
        os.system("rm -f /etc/lightdm/lightdm.conf.d/90-oem-config.conf")
        os.system("rm -rf /root/.config/gtk-3.0")
        with open("/oem/live-packages.list", "r") as fd:
            live_packages = self.keep_language_packages(fd.read().split())
        os.system("apt-get remove --purge --yes --force-yes %s" % " ".join(live_packages))
        os.system("rm -f /oem/live-packages.list")
        self.write_choices("choices-oem-config.log")
        self.write_initial_status()
        os.system("rm -f /target")
        os.system("touch /oem/done.flag") # Leave a flag for mintsystem to clean up the OEM user account

        self.update_progress(100, False, True, _("Installation finished"))
        print(" --> All done")


    def log_boot_environment(self, title, firmware_entries=False):
        # Information needed to diagnose bootloader problems, written to live-installer.log
        print(" --> Boot environment (%s)" % title)
        print("     Booted in UEFI mode: %s (/sys/firmware/efi %s, /proc/efi %s)" % (
            self.setup.gptonefi,
            "exists" if os.path.exists("/sys/firmware/efi") else "missing",
            "exists" if os.path.exists("/proc/efi") else "missing"))
        print("     efivars mounted: %s" % os.path.isdir("/sys/firmware/efi/efivars"))
        print("     Kernel: %s" % get_process_output("uname -r"))
        print("     Kernel command line: %s" % get_process_output("cat /proc/cmdline"))
        print("     Virtualization: %s" % get_process_output("systemd-detect-virt"))
        print(get_process_output("lsblk -o NAME,SIZE,TYPE,FSTYPE,PTTYPE,PARTTYPENAME,MOUNTPOINTS"))
        if firmware_entries:
            print(get_process_output("efibootmgr -v"))

    def start_installation(self):

        # mount the media location.
        print(" --> Installation started")
        self.log_boot_environment("before installation")
        if(not os.path.exists("/target")):
            if (self.setup.skip_mount):
                self.set_critical_error(message=_("ERROR: You must first manually mount your target filesystem(s) at /target to do a custom install!"))
                return
            os.mkdir("/target")
        if(not os.path.exists("/source")):
            os.mkdir("/source")

        os.system("umount --force /target/sys/firmware/efi/efivars")
        os.system("umount --force /target/dev/shm")
        os.system("umount --force /target/dev/pts")
        os.system("umount --force /target/dev/")
        os.system("umount --force /target/sys/")
        os.system("umount --force /target/proc/")
        os.system("umount --force /target/run/")

        # Mount the installation media
        print(" --> Mounting partitions")
        self.update_progress(50, False, False, _("Mounting partitions..."))
        media = f"{self.casper}/filesystem.squashfs"
        if not os.path.exists(media) and not __debug__:
            print("Live medium expected at %s" % media)
            self.set_critical_error(message=_("Live medium not found!"))
            return
        print(" ------ Mounting %s on %s" % (media, "/source/"))
        self.do_mount(media, "/source/", "squashfs", options="loop")

        def rootiest_first(parta, partb):
            if parta.mount_as == None or parta.mount_as == "" or \
               partb.mount_as == None or partb.mount_as == "":
                return 0

            if len(parta.mount_as) > len(partb.mount_as):
                return 1
            elif len(partb.mount_as) > len(parta.mount_as):
                return -1
            else:
                return 0

        self.setup.partitions.sort(key=cmp_to_key(rootiest_first))

        print("********** Partition mount order ***")
        for part in self.setup.partitions:
            print(part.mount_as)
        print("************************************")

        if (not self.setup.skip_mount):
            if self.setup.automated:
                self.create_partitions()
            else:
                self.format_partitions()
                self.mount_partitions()
            self.create_swapfile()

        if self.setup.skip_mount:
            # In advanced mode, the target filesystem is mounted by the user
            # make sure its permissions/ownership are set properly
            os.system("chown root:root /target")
            os.system("chmod 755 /target")

        # Transfer the files
        SOURCE = "/source/"
        DEST = "/target/"
        EXCLUDE_DIRS = "home/* dev/* proc/* sys/* tmp/* run/* mnt/* media/* lost+found source target".split()
        num_copied = 0
        # (Valid) assumption: num-of-files-to-copy ~= num-of-used-inodes-on-/
        num_files = int(subprocess.getoutput("df --inodes /{src} | awk 'END{{ print $3 }}'".format(src=SOURCE.strip('/'))))
        print(f" --> Copying {num_files} files")
        rsync_filter = ' '.join('--exclude=' + SOURCE + d for d in EXCLUDE_DIRS)
        rsync = subprocess.Popen("rsync --verbose --archive --no-D --acls "
                                 "--hard-links --xattrs {rsync_filter} "
                                 "{src}* {dst}".format(src=SOURCE, dst=DEST, rsync_filter=rsync_filter),
                                 shell=True, encoding='utf-8', errors='ignore', stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        while rsync.poll() is None:
            line = rsync.stdout.readline()
            if not line:  # still copying the previous file, just wait
                time.sleep(0.1)
            else:
                num_copied = min(num_copied + 1, num_files)
                percentage = int(float(num_copied) / float(num_files) * 100)
                self.update_progress(percentage, False, False, _("Copying files..."))
        print("rsync exited with returncode: " + str(rsync.poll()))
        # Detect rsync errors
        # 23 and 24 are partial transfers, not critical errors
        # the other non-zero codes are rsync failing
        if rsync.poll() not in (0, 23, 24):
            message = _("The system files could not be copied to the disk.")
            if shutil.disk_usage("/target").total < 20 * 1000 ** 3:
                message += " " + _("The partition is probably too small.")
            raise Exception(message + " " + _("The installation will stop."))

        # chroot
        print(" --> Chrooting")
        self.update_progress(10, False, False, _("Entering the system..."))
        os.system("mount --bind /dev/ /target/dev/")
        os.system("mount --bind /dev/shm /target/dev/shm")
        os.system("mount --bind /dev/pts /target/dev/pts")
        os.system("mount --bind /sys/ /target/sys/")
        os.system("mount --bind /proc/ /target/proc/")
        os.system("mount --bind /run/ /target/run/")
        os.system("mv /target/etc/resolv.conf /target/etc/resolv.conf.bk")
        os.system("cp -f /etc/resolv.conf /target/etc/resolv.conf")

        if os.path.exists("/sys/firmware/efi/efivars"):
            os.system("mkdir -p /target/sys/firmware/efi/efivars")
            os.system("mount --bind /sys/firmware/efi/efivars /target/sys/firmware/efi/efivars/")

        kernelversion= subprocess.getoutput("uname -r")
        os.system(f"cp {self.casper}/vmlinuz /target/boot/vmlinuz-{kernelversion}")
        found_initrd = False
        for initrd in [f"{self.casper}/initrd.img", f"{self.casper}/initrd.lz"]:
            if os.path.exists(initrd):
                os.system("cp %s /target/boot/initrd.img-%s" % (initrd, kernelversion))
                found_initrd = True
                break

        if not found_initrd:
            print("WARNING: No initrd found!!")

        # Prepare directory for oem_config
        if self.setup.oem_mode:
            os.system("mkdir -p /target/oem/")

        # remove live-packages (or w/e)
        print(" --> Removing live packages")
        self.update_progress(20, False, False, _("Removing live configuration (packages)"))
        with open(f"{self.manifest}-remove", "r") as fd:
            line = " ".join(self.keep_language_packages(fd.read().split()))
        if self.setup.oem_mode:
            # in OEM mode don't remove pkgs just yet
            self.do_run_in_chroot(f'echo "{line}" > /oem/live-packages.list')
            self.do_run_in_chroot("rm -f /usr/share/applications/debian-installer-launcher.desktop")
        else:
            self.do_run_in_chroot("apt-get remove --purge --yes --force-yes %s" % line)

        # remove live leftovers
        self.do_run_in_chroot("rm -rf /etc/live")
        self.do_run_in_chroot("rm -rf /lib/live")
        self.do_run_in_chroot("rm -rf /etc/casper*")
        self.do_run_in_chroot("rm -rf /lib/casper")
        self.do_run_in_chroot("rm -rf /usr/lib/casper")
        self.do_run_in_chroot("rm -rf /usr/share/casper")

        # add new user
        self.update_progress(30, False, False, _("Adding new user to the system"))
        self.setup_user()

        # Lock and delete root password
        self.do_run_in_chroot("passwd -dl root")

        # Set LightDM to show user list by default
        self.do_run_in_chroot(r"sed -i -r 's/^#?(greeter-hide-users)\s*=.*/\1=false/' /etc/lightdm/lightdm.conf")

        # /etc/fstab and crypttab
        self.update_progress(40, False, False, _("Writing filesystem mount information to /etc/fstab"))
        self.write_fstab()
        self.write_crypttab()

    def create_partitions(self):
        # Create partitions on the selected disk (automated installation)
        partition_prefix = partitioning.get_device_naming_scheme_prefix(self.setup.disk)
        # The partitions in order: BIOS boot (BIOS computers only), EFI System Partition, boot (encrypted installs only), root
        number = 0
        if not self.setup.gptonefi:
            number += 1
        number += 1
        self.auto_efi_partition = self.setup.disk + partition_prefix + str(number)
        if self.setup.luks:
            number += 1
            self.auto_boot_partition = self.setup.disk + partition_prefix + str(number)
        else:
            self.auto_boot_partition = None
        number += 1
        self.auto_root_partition = self.setup.disk + partition_prefix + str(number)

        self.auto_root_physical_partition = self.auto_root_partition

        # Create partitions
        self.update_progress(25, False, False, _("Creating partitions on %s") % self.setup.disk)
        print(" --> Creating partitions on %s" % self.setup.disk)
        disk_device = parted.getDevice(self.setup.disk)
        partitioning.full_disk_format(disk_device, create_boot=(self.auto_boot_partition is not None))

        # Encrypt root partition. The passphrase is fed to cryptsetup on
        # stdin (--key-file -), never as a command argument: this keeps it
        # out of the process table (ps) and out of any logs. Previously the
        # engine built 'echo -n <pass> | cryptsetup ...', so the passphrase
        # was briefly visible to any local user running ps.
        if self.setup.luks:
            print(" --> Encrypting root partition %s" % self.auto_root_partition)
            subprocess.run("cryptsetup luksFormat -c aes-xts-plain64 -h sha256 -s 512 --key-file - %s" % self.auto_root_partition,
                           shell=True, input=self.setup.passphrase1.encode("utf-8"))
            print(" --> Opening root partition %s" % self.auto_root_partition)
            subprocess.run("cryptsetup luksOpen --key-file - %s %s" % (self.auto_root_partition, LUKS_NAME),
                           shell=True, input=self.setup.passphrase1.encode("utf-8"))
            self.auto_root_partition = "/dev/mapper/%s" % LUKS_NAME
            # The partition was formatted before being encrypted, so create the filesystem inside the encrypted device
            print(" --> Formatting the encrypted root partition %s" % self.auto_root_partition)
            if os.system("mkfs.ext4 -F %s" % self.auto_root_partition) != 0:
                raise Exception(_("The partition %s could not be formatted. The installation will stop. Restart the computer and try again.") % self.auto_root_partition)

        self.do_mount(self.auto_root_partition, "/target", "ext4", None)
        if (self.auto_boot_partition is not None):
            os.system("mkdir -p /target/boot")
            self.do_mount(self.auto_boot_partition, "/target/boot", "ext4", None)
        if (self.auto_efi_partition is not None):
            os.system("mkdir -p /target/boot/efi")
            self.do_mount(self.auto_efi_partition, "/target/boot/efi", "vfat", None)

    def create_swapfile(self):
        # The swap is a file in the root filesystem, so it is encrypted along with it.
        self.swapfile_created = False
        self.resume_arguments = []
        enabled = self.setup.swapfile if self.setup.swapfile is not None else self.setup.automated
        if not enabled:
            return
        size = self.setup.swapfile_size or partitioning.get_swapfile_size_mb("/target")
        print(" --> Creating a %d MB swapfile" % size)
        path = "/target/swapfile"
        self.swapfile_created = (os.system("fallocate -l %dM %s" % (size, path)) == 0
                                 and os.system("chmod 600 %s" % path) == 0
                                 and os.system("mkswap %s" % path) == 0)
        if not self.swapfile_created:
            print(" --> Could not create the swapfile, the system will have no swap")
            os.system("rm -f %s" % path)
        elif size >= partitioning.get_ram_mb():
            self.resume_arguments = self.get_resume_arguments(path)

    def get_resume_arguments(self, path):
        # Hibernation needs the filesystem holding the swapfile and the offset of the file in it, as mintsysadm computes them.
        # It is only possible when the swapfile can hold the memory.
        uuid = subprocess.getoutput("findmnt -no UUID -T %s" % path).strip()
        output = subprocess.getoutput("LANG=C filefrag -v %s" % path)
        try:
            block_size = int(re.search(r"blocks of (\d+) bytes", output).group(1))
            extent = re.search(r"^\s*0:\s+\d+\.\.\s*\d+:\s+(\d+)\.\.", output, re.MULTILINE)
            offset = int(extent.group(1)) * block_size // 4096
        except (AttributeError, ValueError):
            offset = None
        if not uuid or offset is None:
            print(" --> Could not find the resume offset, hibernation will not be set up")
            return []
        print(" --> Hibernation: resume=UUID=%s resume_offset=%d" % (uuid, offset))
        return ["resume=UUID=" + uuid, "resume_offset=%d" % offset]

    def format_partitions(self):
        for partition in self.setup.partitions:
            if(partition.format_as is not None and partition.format_as != ""):
                # report it. should grab the total count of filesystems to be formatted ..
                self.update_progress(25, True, False, _("Formatting partitions..."))

                if partition.keep_subvolumes:
                    # Not formatted, only the @ subvolume is deleted. The new one is created when the partition is mounted.
                    print("EXECUTING: deleting the @ subvolume of %s" % partition.path)
                    os.system("mkdir -p %s" % partitioning.TMP_MOUNTPOINT)
                    if os.system("mount %s %s" % (partition.path, partitioning.TMP_MOUNTPOINT)) != 0:
                        raise Exception(_("The partition %s could not be mounted. The installation will stop. Restart the computer and try again.") % partition.path)
                    deleted = os.system("btrfs subvolume delete --recursive %s/@" % partitioning.TMP_MOUNTPOINT)
                    os.system("umount %s" % partitioning.TMP_MOUNTPOINT)
                    if deleted != 0:
                        raise Exception(_("The @ subvolume of %s could not be deleted. The installation will stop. Restart the computer and try again.") % partition.path)
                    partition.type = "btrfs"
                    continue

                #Format it
                if partition.format_as == "swap":
                    cmd = "mkswap %s" % partition.path
                else:
                    if (partition.format_as in ['ext2', 'ext3', 'ext4']):
                        cmd = "mkfs.%s -F %s" % (partition.format_as, partition.path)
                    elif (partition.format_as == "jfs"):
                        cmd = "mkfs.%s -q %s" % (partition.format_as, partition.path)
                    elif (partition.format_as in ["btrfs", "xfs"]):
                        cmd = "mkfs.%s -f %s" % (partition.format_as, partition.path)
                    elif (partition.format_as == "vfat"):
                        cmd = "mkfs.%s %s -F 32" % (partition.format_as, partition.path)
                    else:
                        cmd = "mkfs.%s %s" % (partition.format_as, partition.path) # works with bfs, minix, msdos, ntfs, vfat

                print("EXECUTING: '%s'" % cmd)
                self.exec_cmd(cmd)
                partition.type = partition.format_as

    def mount_partitions(self):
        # Mount the target partition
        for partition in self.setup.partitions:
            if(partition.mount_as is not None and partition.mount_as != ""):
                if partition.mount_as == "/":
                    self.update_progress(75, False, False, _("Mounting %(partition)s on %(mountpoint)s") % {'partition':partition.path, 'mountpoint':"/target/"})
                    print(" ------ Mounting partition %s on %s" % (partition.path, "/target/"))
                    fs = partition.type
                    if fs == "fat32":
                        fs = "vfat"
                    self.do_mount(partition.path, "/target", fs, None)
                    if fs == "btrfs":
                        # Create subvolumes for Btrfs
                        os.system("btrfs subvolume create /target/@")
                        os.system("btrfs subvolume list -p /target")
                        print(" ------ Umount btrfs to remount subvolume @")
                        os.system("umount --force /target")
                        self.do_mount(partition.path, "/target", fs, "subvol=@")
                        if not self.setup_has_dedicated_home():
                            # If there is no dedicated home partition, add a @home subvolume to /
                            os.system("mkdir -p /target/home")
                            self.do_mount(partition.path, "/target/home", fs, None)
                            os.system("btrfs subvolume create /target/home/@home")
                            os.system("btrfs subvolume list -p /target/home")
                            print(" ------- Umount btrfs to remount subvolume @home")
                            os.system("umount --force /target/home")
                            self.do_mount(partition.path, "/target/home", fs, "subvol=@home")
                    break

        # Mount the other partitions
        for partition in self.setup.partitions:
            if(partition.mount_as is not None and partition.mount_as != "" and partition.mount_as != "/" and partition.mount_as != "swap"):
                print(" ------ Mounting %s on %s" % (partition.path, "/target" + partition.mount_as))
                os.system("mkdir -p /target" + partition.mount_as)
                fs = partition.type
                if fs == "fat16" or fs == "fat32":
                    fs = "vfat"
                self.do_mount(partition.path, "/target" + partition.mount_as, fs, None)
                if partition.mount_as == "/home" and fs == "btrfs":
                    # Dedicated home partition with Btrfs, needs a @home subvolume
                    os.system("btrfs subvolume create /target/home/@home")
                    os.system("btrfs subvolume list -p /target/home")
                    print(" ------- Umount btrfs to remount subvolume @home")
                    os.system("umount --force /target/home")
                    self.do_mount(partition.path, "/target/home", fs, "subvol=@home")

    def get_gpu_modules(self):
        # Kernel modules of the graphics drivers used by the live session.
        # NVIDIA drivers are skipped: nouveau's firmware is too big for the
        # initramfs, and loading it there would block the proprietary driver.
        modules = set()
        for card in glob("/sys/class/drm/card*"):
            module = os.path.join(card, "device", "driver", "module")
            if os.path.exists(module):
                name = os.path.basename(os.path.realpath(module))
                if name != "nouveau" and not name.startswith("nvidia"):
                    modules.add(name)
        return sorted(modules)

    def add_initramfs_module(self, module, path="/target/etc/initramfs-tools/modules"):
        with open(path, "a+") as f:
            f.seek(0)
            content = f.read()
            lines = [line.split() for line in content.splitlines()]
            if [module] in [line[:1] for line in lines]:
                return
            if content and not content.endswith("\n"):
                f.write("\n")
            f.write(f"{module}\n")

    def get_blkid(self, path):
        uuid = path # If we can't find the UUID we use the path
        blkid = get_process_output('blkid').split('\n')
        for blkid_line in blkid:
            blkid_elements = blkid_line.split(':')
            if blkid_elements[0] == path:
                blkid_mini_elements = blkid_line.split()
                for blkid_mini_element in blkid_mini_elements:
                    if "UUID=" in blkid_mini_element:
                        uuid = blkid_mini_element.replace('"', '').strip()
                        break
                break
        return uuid

    def setup_has_dedicated_home(self):
        # Find out if there is a dedicated home partition
        has_dedicated_home = False
        for partition in self.setup.partitions:
            if partition.mount_as == "/home":
                has_dedicated_home = True
                break
        return has_dedicated_home

    def write_fstab(self, path="/target/etc/fstab"):
        # write the /etc/fstab
        print(" --> Writing fstab")
        fstab = open(path, "w")
        fstab.write("#### Static Filesystem Table File\n")
        if(not self.setup.skip_mount):
            if self.setup.automated:
                fstab.write("# %s\n" % self.auto_root_partition)
                fstab.write("%s /  ext4 errors=remount-ro 0 1\n" % self.get_blkid(self.auto_root_partition))
                if (self.auto_boot_partition is not None):
                    fstab.write("# %s\n" % self.auto_boot_partition)
                    fstab.write("%s /boot  ext4 errors=remount-ro 0 1\n" % self.get_blkid(self.auto_boot_partition))
                if (self.auto_efi_partition is not None):
                    fstab.write("# %s\n" % self.auto_efi_partition)
                    fstab.write("%s /boot/efi  vfat umask=0077 0 1\n" % self.get_blkid(self.auto_efi_partition))
            else:
                for partition in self.setup.partitions:
                    if (partition.mount_as is not None and partition.mount_as != "" and partition.mount_as != "None"):
                        fs = partition.type
                        if fs == "fat16" or fs == "fat32":
                            fs = "vfat"
                        fstab.write("# %s\n" % (partition.path))
                        fstab_fsck_option = "0"
                        if fs != "btrfs" and partition.mount_as in ["/", "/boot", "/boot/efi"]:
                            fstab_fsck_option = "1"
                        if "ext" in fs:
                            fstab_mount_options = "rw,errors=remount-ro"
                        elif fs == "btrfs" and partition.mount_as == "/":
                            fstab_mount_options = "subvol=@,defaults,noatime,compress=zstd:1"
                        elif fs == "btrfs" and partition.mount_as == "/home":
                            fstab_mount_options = "subvol=@home,defaults,noatime,compress=zstd:1"
                        elif fs == "vfat" and partition.mount_as == "/boot/efi":
                            fstab_mount_options = "umask=0077"
                        else:
                            fstab_mount_options = "defaults"

                        partition_uuid = self.get_blkid(partition.path)
                        if fs == "swap":
                            fstab.write("%s\tswap\tswap\tsw\t0\t0\n" % partition_uuid)
                        else:
                            fstab.write("%s\t%s\t%s\t%s\t%s\t%s\n" % (partition_uuid, partition.mount_as, fs, fstab_mount_options, "0", fstab_fsck_option))

                        if fs == "btrfs" and partition.mount_as == "/" and not self.setup_has_dedicated_home():
                            # Special case, if / is btrfs and there is no dedicated /home, add the @home subvolume to /
                            fstab.write("%s\t%s\t%s\t%s\t%s\t%s\n" % (partition_uuid, "/home", "btrfs", "subvol=@home,defaults,noatime,compress=zstd:1", "0", "0"))
            if self.swapfile_created:
                fstab.write("# /swapfile\n")
                fstab.write("/swapfile none   swap sw 0 0\n")
        fstab.close()

    def write_crypttab(self, path="/target/etc/crypttab"):
        if self.setup.luks:
            os.system(f"echo '{LUKS_NAME}   {self.get_blkid(self.auto_root_physical_partition)}   none   luks,discard,tries=3' >> {path}")

    def finish_installation(self):

        self.update_progress(50, False, False, _("Setting hostname"))
        self.setup_hostname()

        self.update_progress(55, False, False, _("Setting locale"))
        self.setup_locale()

        self.update_progress(60, False, False, _("Setting timezone"))
        self.setup_timezone()

        self.update_progress(65, False, False, _("Localizing packages"))
        self.setup_localization()

        self.update_progress(67, False, False, _("Installing language support..."))
        self.install_language_support()

        if os.path.exists("/etc/linuxmint/info"):
            # drivers
            print(" --> Installing drivers")
            self.update_progress(70, False, False, _("Installing drivers"))

            # Broadcom
            drivers = subprocess.getoutput("mint-drivers")
            if "broadcom-sta-dkms" in drivers:
                try:
                    os.system("mkdir -p /target/debs")
                    os.system(f"cp {self.pool}/non-free/b/broadcom-sta/*.deb /target/debs/")
                    self.do_run_in_chroot("dpkg -i /debs/*")
                    self.do_run_in_chroot("modprobe wl")
                    os.system("rm -rf /target/debs")
                except:
                    print("Failed to install Broadcom drivers")

            # NVIDIA
            driver = "/usr/share/live-installer/nvidia-driver.tar.gz"
            if os.path.exists(driver):
                if "install-nvidia" in subprocess.getoutput("cat /proc/cmdline"):
                    print(" --> Installing NVIDIA driver")
                    try:
                        self.do_run_in_chroot("tar zxvf %s" % driver)
                        self.do_run_in_chroot("DEBIAN_FRONTEND=noninteractive dpkg -i --force-depends nvidia-driver/*.deb")
                        self.do_run_in_chroot("rm -rf nvidia-driver")
                    except Exception as e:
                        print("Failed to install NVIDIA driver: ", e)

                os.system("rm -f /target/usr/share/live-installer/nvidia-driver.tar.gz")

        # set the keyboard options..
        self.update_progress(75, False, False, _("Setting keyboard options"))
        self.setup_keyboard()

        self.copy_network_config()
        self.copy_bluetooth_config()

        # Perform OS adjustments
        if os.path.exists("/target/usr/lib/linuxmint/mintSystem/mint-adjust.py"):
            self.do_run_in_chroot("/usr/lib/linuxmint/mintSystem/mint-adjust.py")

        if self.setup.luks:
            for module in ["aes-i586", "aes_x86_64", "dm-crypt", "dm-mod", "xts"]:
                self.add_initramfs_module(module)
            for module in self.get_gpu_modules():
                self.add_initramfs_module(module)
            with open("/target/etc/default/grub.d/61_live-installer.cfg", "w") as f:
                f.write("#! /bin/sh\n")
                f.write("set -e\n\n")
                f.write('GRUB_CMDLINE_LINUX="cryptdevice=%s:%s root=%s"\n' % (self.get_blkid(self.auto_root_physical_partition), LUKS_NAME, self.auto_root_partition))
            self.do_run_in_chroot("echo 'w /sys/power/disk - - - - shutdown' > /etc/tmpfiles.d/encrypted-swap.conf")

        if self.resume_arguments:
            os.makedirs("/target/etc/default/grub.d", exist_ok=True)
            with open("/target/etc/default/grub.d/62_live-installer-resume.cfg", "w") as f:
                f.write("#! /bin/sh\n")
                f.write("set -e\n\n")
                f.write('GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT %s"\n' % " ".join(self.resume_arguments))

        # write MBR (grub)
        print(" --> Configuring Grub")
        if self.setup.grub_device:
            self.update_progress(80, False, False, _("Installing bootloader"))
            if os.path.ismount("/target/boot/efi"):
                # ESP mounted, we need the EFI grub pkgs (both BIOS and EFI modes)
                print(" --> Installing signed boot loader")
                os.system("mkdir -p /target/debs")
                pkgs_to_install = ["grub-efi-amd64-bin", "grub-efi-amd64-unsigned", "grub-efi-amd64-signed", "shim-signed"]
                for pkg in pkgs_to_install:
                    matches = glob(f"{self.pool}/main/**/{pkg}_*.deb", recursive=True)
                    if not matches:
                        raise Exception(f"Missing packages on the ISO: {pkg}")
                    os.system(f"cp {max(matches)} /target/debs/")
                self.do_run_in_chroot("dpkg -i /debs/*")
                os.system("rm -rf /target/debs")
                # remove the MOK key generated by shim-signed. We want debconf to trigger the enrollment
                # of a new one when the user installs the first proprietary driver package that needs it
                os.system("rm -rf /target/var/lib/shim-signed/mok/*")
            else:
                # No ESP mounted
                if self.setup.gptonefi:
                    # EFI MODE with no ESP mounted.
                    # ERROR OUT!
                    raise Exception("An EFI system partition must be mounted on /target/boot/efi for the installer to set up the bootloader in EFI mode!")
                else:
                    # BIOS MODE with no ESP mounted.
                    # grub-pc is already in the ISO, so there's nothing to do.
                    pass

            grub_install_commands = []
            if self.setup.gptonefi:
                grub_install_commands.append("grub-install --force --target=x86_64-efi %s" % self.setup.grub_device)
            else:
                grub_install_commands.append("grub-install --force %s" % self.setup.grub_device)
                if os.path.ismount("/target/boot/efi"):
                    # BIOS mode with an ESP, also install the EFI grub so the disk can boot in either mode
                    grub_install_commands.append("grub-install --force --target=x86_64-efi %s" % self.setup.grub_device)
            for command in grub_install_commands:
                if self.do_run_in_chroot(command) != 0:
                    self.set_critical_error(message=_("WARNING: The grub bootloader was not installed properly! The installed system may not boot."))
            if not self.setup.gptonefi:
                # Special case for BIOS mode with MBR partition table -> ensure a partition is marked as active for booting
                try:
                    disk = parted.newDisk(parted.getDevice(self.setup.grub_device))
                    if disk.type == "msdos":
                        already_active = False
                        for partition in disk.partitions:
                            if partition.getFlag(parted.PARTITION_BOOT):
                                already_active = True
                                break
                        if not already_active:
                            # Prefer the partition holding /boot (or /), if it is on this disk and primary
                            if os.path.ismount("/target/boot"):
                                boot_mountpoint = "/target/boot"
                            else:
                                boot_mountpoint = "/target"
                            boot_path = subprocess.getoutput("findmnt -n -o SOURCE %s" % boot_mountpoint).split("[")[0]
                            active_partition = disk.getPartitionByPath(boot_path)
                            if active_partition is None or active_partition.type != parted.PARTITION_NORMAL:
                                # Otherwise the first primary partition
                                active_partition = None
                                for partition in disk.partitions:
                                    if partition.type == parted.PARTITION_NORMAL:
                                        active_partition = partition
                                        break
                            if active_partition is not None:
                                print(" --> Setting the boot flag on %s" % active_partition.path)
                                os.system("parted -s %s set %d boot on" % (self.setup.grub_device, active_partition.number))
                except Exception as detail:
                    print("Could not set the active partition on %s: %s" % (self.setup.grub_device, detail))
                # Set the grub device in debconf
                grub_device_id = self.setup.grub_device
                for link in sorted(glob("/dev/disk/by-id/*")):
                    if os.path.realpath(link) == os.path.realpath(self.setup.grub_device):
                        grub_device_id = link
                        break
                self.do_run_in_chroot("echo 'grub-pc grub-pc/install_devices multiselect %s' | debconf-set-selections" % grub_device_id)
                self.do_run_in_chroot("echo 'grub-pc grub-pc/install_devices_empty boolean false' | debconf-set-selections")
                self.do_run_in_chroot("echo 'grub-pc grub-pc/install_devices_empty seen false' | debconf-set-selections")
            # Remove memtest86+ package (it provides multiple memtest unwanted grub entries)
            self.do_run_in_chroot("apt-get remove --purge --yes --force-yes memtest86+")
            #fix not add windows grub entry
            self.do_run_in_chroot("update-grub")
            self.do_configure_grub()
            grub_retries = 0
            while (not self.do_check_grub()):
                self.do_configure_grub()
                grub_retries = grub_retries + 1
                if grub_retries >= 5:
                    self.set_critical_error(message=_("WARNING: The grub bootloader was not configured properly! You need to configure it manually."))
                    break

        # recreate initramfs (needed in case of skip_mount also, to include things like mdadm/dm-crypt/etc in case its needed to boot a custom install)
        print(" --> Configuring Initramfs")
        self.do_run_in_chroot("/usr/sbin/update-initramfs -t -u -k all")
        if self.setup.luks:
            # The target is copied from the live squashfs, so it carries
            # live-boot's diverted update-initramfs: a wrapper that no-ops
            # unless the live medium is mounted at /run/live/medium inside
            # the chroot. /run is bind-mounted non-recursively, so that
            # submount is absent and the call above is silently skipped --
            # the crypttab never reaches the initramfs and the encrypted
            # root can't be unlocked at boot (the system drops to an
            # initramfs shell). Plain installs boot the stock
            # initramfs and are unaffected; only LUKS needs the rebuild.
            #
            # Remove live-boot's initramfs hook (it references a live-only
            # path, /usr/lib/live/boot, and fails on the installed system)
            # and run the real, un-diverted update-initramfs so the crypttab
            # is baked in.
            self.do_run_in_chroot("rm -f /usr/share/initramfs-tools/hooks/live")
            real_update_initramfs = subprocess.getoutput("chroot /target/ /bin/sh -c 'dpkg-divert --truename /usr/sbin/update-initramfs'").strip() or "/usr/sbin/update-initramfs"
            self.do_run_in_chroot("%s -u -k all" % real_update_initramfs)
        self.do_run_in_chroot(self.grub_adjustment_script)
        kernelversion= subprocess.getoutput("uname -r")
        self.do_run_in_chroot("/usr/bin/sha1sum /boot/initrd.img-%s > /var/lib/initramfs-tools/%s" % (kernelversion,kernelversion))

        # Clean APT
        self.update_progress(95, True, False, _("Cleaning APT"))
        self.clean_apt()

        self.log_boot_environment("after installation", firmware_entries=True)
        self.write_choices("choices.log")
        self.write_initial_status()
        self.copy_logs()

        # now unmount it
        print(" --> Unmounting partitions")

        if os.path.exists("/target/sys/firmware/efi/efivars"):
            os.system("umount --force /target/sys/firmware/efi/efivars")

        os.system("umount --force /target/dev/shm")
        os.system("umount --force /target/dev/pts")
        os.system("umount --force /target/boot/efi")
        if self.setup.gptonefi:
            os.system("umount --force /target/media/cdrom")
        os.system("umount --force /target/boot")
        os.system("umount --force /target/dev/")
        os.system("umount --force /target/sys/")
        os.system("umount --force /target/proc/")
        os.system("umount --force /target/run/")
        os.system("rm -f /target/etc/resolv.conf")
        os.system("mv /target/etc/resolv.conf.bk /target/etc/resolv.conf")
        if(not self.setup.skip_mount):
            for partition in self.setup.partitions:
                if(partition.mount_as is not None and partition.mount_as != "" and partition.mount_as != "/" and partition.mount_as != "swap"):
                    self.do_unmount("/target" + partition.mount_as)

            # btrfs subvolumes are mounts, but will block unmounting /target. This will
            # unmount the submounts also.
            cmd = "umount -AR /target"
            print("Unmounting the target root: '%s'" % cmd)
            self.exec_cmd(cmd)
        self.do_unmount("/source")

        self.update_progress(100, False, True, _("Installation finished"))
        print(" --> All done")

    def do_run_in_chroot(self, command):
        command = command.replace('"', "'").strip()
        print("chroot /target/ /bin/sh -c \"%s\"" % command)
        return os.system("chroot /target/ /bin/sh -c \"%s\"" % command)

    def do_configure_grub(self):
        self.update_progress(85, True, False, _("Configuring bootloader"))
        print(" --> Running grub-mkconfig")
        self.do_run_in_chroot("grub-mkconfig -o /boot/grub/grub.cfg")
        grub_output = get_process_output("chroot /target/ /bin/sh -c \"grub-mkconfig -o /boot/grub/grub.cfg\"")
        grubfh = open("/var/log/live-installer-grub-output.log", "w")
        grubfh.writelines(grub_output)
        grubfh.close()

    def do_check_grub(self):
        self.update_progress(90, True, False, _("Checking bootloader"))
        print(" --> Checking Grub configuration")
        time.sleep(5)
        found_entry = False
        if os.path.exists("/target/boot/grub/grub.cfg"):
            self.do_run_in_chroot(self.grub_adjustment_script)
            grubfh = open("/target/boot/grub/grub.cfg", "r", errors="replace")
            for line in grubfh:
                line = line.rstrip("\r\n")
                if ("menuentry" in line and ("class linuxmint" in line or "Linux Mint" in line or "LMDE" in line)):
                    found_entry = True
                    print(" --> Found Grub entry: %s " % line)
            grubfh.close()
            return (found_entry)
        else:
            print("!No /target/boot/grub/grub.cfg file found!")
            return False

    def do_mount(self, device, dest, type, options=None):
        ''' Mount a filesystem '''
        p = None
        if(options is not None):
            cmd = "mount -o %s -t %s %s %s" % (options, type, device, dest)
        else:
            cmd = "mount -t %s %s %s" % (type, device, dest)
        print("EXECUTING: '%s'" % cmd)
        self.exec_cmd(cmd)

    def do_unmount(self, mountpoint):
        ''' Unmount a filesystem '''
        cmd = "umount %s" % mountpoint
        print("EXECUTING: '%s'" % cmd)
        self.exec_cmd(cmd)

    # Execute schell command and return output in a list
    def exec_cmd(self, cmd):
        p = subprocess.Popen(cmd, shell=True, encoding='utf-8', errors='ignore', stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        lstOut = []
        for line in p.stdout.readlines():
            # Strip the line, also from null spaces (strip() only strips white spaces)
            line = line.strip().strip("\0")
            if line != '':
                lstOut.append(line)
        return lstOut

# Represents the choices made by the user
class Setup(object):
    is_mint = False
    oem_mode = False
    language = None
    timezone = None
    keyboard_model = None
    keyboard_layout = None
    keyboard_variant = None
    partitions = [] #Array of PartitionSetup objects
    username = None
    hostname = None
    autologin = False
    ecryptfs = False
    password1 = None
    password2 = None
    real_name = None
    grub_device = None
    disks = []
    automated = True
    disk = None
    diskname = None
    passphrase1 = None
    passphrase2 = None
    luks = False
    swapfile = None  # None: not chosen, a swapfile is created in automated installs
    swapfile_size = 0  # in MB, 0 for the recommended size
    target_disk = None
    gptonefi = False
    # Optionally skip all mouting/partitioning for advanced users with custom setups (raid/dmcrypt/etc)
    # Make sure the user knows that they need to:
    #  * Mount their target directory structure at /target
    #  * NOT mount /target/dev, /target/dev/shm, /target/dev/pts, /target/proc, and /target/sys
    #  * Manually create /target/etc/fstab after start_installation has completed and before finish_installation is called
    #  * Install cryptsetup/dmraid/mdadm/etc in target environment (using chroot) between start_installation and finish_installation
    #  * Make sure target is mounted using the same block device as is used in /target/etc/fstab (eg if you change the name of a dm-crypt device between now and /target/etc/fstab, update-initramfs will likely fail)
    skip_mount = False

    #Descriptions (used by the summary screen)
    keyboard_model_description = None
    keyboard_layout_description = None
    keyboard_variant_description = None

    def print_setup(self):
        if __debug__:
            print("-------------------------------------------------------------------------")
            print("Is Mint: %s" % self.is_mint)
            print("OEM mode: %s" % self.oem_mode)
            print("language: %s" % self.language)
            print("timezone: %s" % self.timezone)
            print("keyboard: %s - %s (%s) - %s - %s (%s)" % (self.keyboard_model, self.keyboard_layout, self.keyboard_variant, self.keyboard_model_description, self.keyboard_layout_description, self.keyboard_variant_description))
            print("user: %s (%s)" % (self.username, self.real_name))
            print("autologin: ", self.autologin)
            print("ecryptfs: ", self.ecryptfs)
            print("hostname: %s " % self.hostname)
            print("passwords match: %s" % (self.password1 == self.password2))
            print("grub_device: %s " % self.grub_device)
            print("skip_mount: %s" % self.skip_mount)
            print("automated: %s" % self.automated)
            if self.automated:
                print("disk: %s (%s)" % (self.disk, self.diskname))
                print("luks: %s" % self.luks)
                print("swapfile: %s (%s MB)" % (self.swapfile, self.swapfile_size))
                print("passphrases match: %s" % (self.passphrase1 == self.passphrase2))
            if (not self.skip_mount):
                print("target_disk: %s " % self.target_disk)
                if self.gptonefi:
                    print("GPT partition table: True")
                else:
                    print("GPT partition table: False")
                print("disks: %s " % self.disks)
                print("partitions:")
                for partition in self.partitions:
                    partition.print_partition()
            print("-------------------------------------------------------------------------")
