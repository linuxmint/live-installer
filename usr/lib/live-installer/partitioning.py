#!/usr/bin/python3
# coding: utf-8
#
import glob
import json
import math
import os
import re
import subprocess
from collections import defaultdict
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk, GLib
import parted
import gettext
import time
from dialogs import QuestionDialog

gettext.install("live-installer", "/usr/share/locale")

# Used as a decorator to run things in the main loop, from another thread
def idle(func):
    def wrapper(*args, **kwargs):
        GLib.idle_add(func, *args, **kwargs)
    return wrapper

def shell_exec(command):
    return subprocess.Popen(command, shell=True, encoding='utf-8', errors='ignore', stdout=subprocess.PIPE)

def getoutput(command):
    return shell_exec(command).stdout.read().strip()

(IDX_PART_PATH,
 IDX_PART_TYPE,
 IDX_PART_DESCRIPTION,
 IDX_PART_FORMAT_AS,
 IDX_PART_MOUNT_AS,
 IDX_PART_SIZE,
 IDX_PART_FREE_SPACE,
 IDX_PART_OBJECT,
 IDX_PART_DISK) = range(9)

def is_efi_supported():
    # Are we running under with efi ?
    os.system("modprobe efivars >/dev/null 2>&1")
    return os.path.exists("/proc/efi") or os.path.exists("/sys/firmware/efi")

def path_exists(*args):
    return os.path.exists(os.path.join(*args))

TMP_MOUNTPOINT = '/tmp/live-installer/tmpmount'
DUMMY_DISK = '/tmp/live-installer/dummy-disk.img'
RESOURCE_DIR = '/usr/share/live-installer/'

EFI_MOUNT_POINT = '/boot/efi'
SWAP_MOUNT_POINT = 'swap'

def _active_swaps():
    try:
        with open('/proc/swaps', 'r') as f:
            return [line.split()[0] for line in f.readlines()[1:] if line.split()]
    except OSError:
        return []

def get_mounted_target_partitions(partitions):
    mounted = []
    swaps = _active_swaps()
    for p in partitions:
        if not p.format_as:
            continue
        target = subprocess.run(['findmnt', '-n', '-o', 'TARGET', '--source', p.path],
                                capture_output=True, text=True).stdout.strip()
        if (target and target != TMP_MOUNTPOINT) or p.path in swaps:
            mounted.append(p.path)
    return mounted

def get_mounted_partitions_on_target_disk(disk_path):
    # Return mounted device paths (including active swap) whose source
    # begins with disk_path.
    paths = []
    output = subprocess.run(['findmnt', '-nro', 'SOURCE,TARGET'],
                            capture_output=True, text=True).stdout
    for line in output.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        source, target = parts
        if source.startswith(disk_path) and target != TMP_MOUNTPOINT:
            paths.append(source)
    for swap in _active_swaps():
        if swap.startswith(disk_path) and swap not in paths:
            paths.append(swap)
    return paths

def unmount_partitions(paths):
    # Try to release each device path (umount, or swapoff for active swap).
    # Returns a list of error strings.
    failed = []
    swaps = _active_swaps()
    for path in paths:
        cmd = ['swapoff', path] if path in swaps else ['umount', path]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            err = (result.stderr or result.stdout).strip() or _("unknown error")
            failed.append(err)
    return failed

with open(RESOURCE_DIR + 'disk-partitions.html') as f:
    DISK_TEMPLATE = f.read()
    # cut out the single partition (skeleton) block
    PARTITION_TEMPLATE = re.search(r'CUT_HERE([\s\S]+?)CUT_HERE', DISK_TEMPLATE, re.MULTILINE).group(1)
    # delete the skeleton from original
    DISK_TEMPLATE = DISK_TEMPLATE.replace(PARTITION_TEMPLATE, '')
    # duplicate all { or } in original CSS so they don't get interpreted as part of string formatting
    DISK_TEMPLATE = re.sub(r'<style>[\s\S]+?</style>', lambda match: match.group().replace('{', '{{').replace('}', '}}'), DISK_TEMPLATE)


def get_live_device():
    for mount_point in ("/cdrom", "/run/live/medium"):
        source = subprocess.getoutput("findmnt -n -o SOURCE %s" % mount_point).split('\n')[0].strip()
        if source.startswith("/dev/"):
            parent = subprocess.getoutput("lsblk -dn -o PKNAME %s" % source).strip()
            return "/dev/%s" % parent if parent else source
    return None

# The name and size of each disk, shown in separate columns of the partition list
disk_names = {}

def get_disks():
    disks = []
    live_device = get_live_device()
    print("Live device: %s" % live_device)
    lsblk = shell_exec('LC_ALL=en_US.UTF-8 lsblk -rindo TYPE,NAME,RM,SIZE,MODEL | sort -k3,2')
    for line in lsblk.stdout:
        try:
            # Extract info from blkid output
            elements = line.strip().split(" ", 4)
            if len(elements) < 4:
                print("Can't parse blkid output: %s" % elements)
                continue
            device_type, device, removable, size = elements[0], elements[1], elements[2], elements[3]
            if len(elements) < 5:
                # No model info in blkid output
                model = elements[1]
            else:
                model = elements[4]

            if __debug__ and device_type == "loop" and subprocess.getoutput("losetup -nO BACK-FILE /dev/%s" % device) == DUMMY_DISK:
                device_type, model = "disk", "Dummy HDD"  # the disk image of ./test

            # Exclude non-disk devices (/dev/loop0 for instance)
            if device_type != "disk":
                print("Excluding %s (not disk type)" % device)
                continue
            device = "/dev/" + device
            # Exclude the live device
            if device == live_device:
                print("Excluding %s (detected as the live device)" % device)
                continue
            # Exclude unwanted devices
            if device in ['/dev/sr0', '/dev/sr1', '/dev/cdrom', '/dev/dvd', '/dev/fd0']:
                print("Excluding %s" % device)
                continue
            # Exclude hardware eMMC hardware devices
            if re.match("/dev/mmcblk[0-9]+boot[0-9]+$", device):
                print("Excluding %s (eMMC hardware device)" % device)
                continue
            if re.match("/dev/mmcblk[0-9]+rpmb$", device):
                print("Excluding %s (eMMC hardware device)" % device)
                continue

            # Convert size to manufacturer's size (i.e. GB, not GiB)
            unit_index = 'BKMGTPEZY'.index(size.upper()[-1])
            value = float(size[:-1]) * (1024/1000)**unit_index
            while value >= 1000 and unit_index < 8:
                value /= 1000
                unit_index += 1
            l10n_unit = [_('B'), _('kB'), _('MB'), _('GB'), _('TB'), 'PB', 'EB', 'ZB', 'YB'][unit_index]
            size = ("%d" % value if value >= 100 else ("%.1f" % value).rstrip('0').rstrip('.')) + " " + l10n_unit
            model = model.replace("\\x20", " ")
            name = model.strip()
            description = '{} ({})'.format(name, size)
            if int(removable):
                name = _('Removable:') + ' ' + name
                description = _('Removable:') + ' ' + description
            disk_names[device] = (name, size)
            disks.append((device, description))
        except Exception as detail:
            print("Could not parse blkid output: %s (%s)" % (line, detail))
    return disks

def partitions_tooltip(treeview, x, y, keyboard_mode, tooltip):
    is_row, tree_x, tree_y, model, path, iter = treeview.get_tooltip_context(x, y, keyboard_mode)
    if not is_row:
        return False
    row = model[iter]
    partition = row[IDX_PART_OBJECT]
    if partition is None:
        tooltip.set_markup(row[IDX_PART_PATH])  # the name of a disk, which may be cut in the table
        return True
    if not row[IDX_PART_PATH]:
        return False
    text = row[IDX_PART_PATH]
    if partition.subvolumes:
        text += "\n" + _("Subvolumes: %s") % ", ".join(partition.subvolumes)
    tooltip.set_text(text)
    return True

def build_partitions(_installer):
    global installer
    installer = _installer
    installer.window.get_window().set_cursor(Gdk.Cursor.new(Gdk.CursorType.WATCH))  # "busy" cursor
    installer.window.set_sensitive(False)
    print("Starting PartitionSetup()")
    partition_setup = PartitionSetup()
    print("Finished PartitionSetup()")
    if partition_setup.disks:
        installer._selected_disk = partition_setup.disks[0][0]
        print("Loading HTML string")
        installer.partitions_browser.load_html(partition_setup.get_html(installer._selected_disk), 'file:///')
    print("Showing the partition screen")
    installer.builder.get_object("scrolled_partitions").show_all()
    installer.builder.get_object("treeview_disks").set_model(partition_setup)
    for mount_point in (EFI_MOUNT_POINT, SWAP_MOUNT_POINT):
        auto_assign_mount_point(mount_point)
    installer.builder.get_object("treeview_disks").expand_all()
    # The type of a btrfs partition is followed by its subvolumes, as in "btrfs (@, @home)"
    if any(partition.type == "btrfs" for partition in installer.setup.partitions):
        type_width = 130
    else:
        type_width = 70
    installer.builder.get_object("treeview_disks").get_column(IDX_PART_TYPE).set_min_width(type_width)
    installer.window.get_window().set_cursor(None)
    installer.window.set_sensitive(True)

def selection_changed(selection):
    model, iter = installer.builder.get_object("treeview_disks").get_selection().get_selected()
    if not iter: return
    row = model[iter]
    partition = row[IDX_PART_OBJECT]
    if (partition is None or partition.partition.type == parted.PARTITION_EXTENDED or partition.partition.number == -1):
        installer.builder.get_object("button_edit").set_sensitive(False)
    else:
        installer.builder.get_object("button_edit").set_sensitive(True)
    update_html_preview(selection)

def update_html_preview(selection):
    model, row = selection.get_selected()
    try: disk = model[row][IDX_PART_DISK]
    except (TypeError, IndexError): return  # no disk is selected or no disk available
    if disk != installer._selected_disk:
        installer._selected_disk = disk
        installer.partitions_browser.load_html(model.get_html(disk), 'file:///')

def edit_partition_dialog(*args):
    ''' assign the partition ... '''
    model, iter = installer.builder.get_object("treeview_disks").get_selection().get_selected()
    if not iter: return
    row = model[iter]
    partition = row[IDX_PART_OBJECT]
    if partition is None:
        return  # a disk
    if partition.type in ('LUKS', 'LVM'):
        if QuestionDialog(_("Installer"), _("To install on an encrypted or LVM partition, you'll need Expert mode. In this mode, you mount the partitions and write fstab and crypttab yourself."),
                          "<b>%s</b>" % _("Do you want to switch to Expert mode?"), installer.window):
            installer.activate_page(installer.PAGE_CUSTOMWARNING)
        return
    if (partition.partition.type != parted.PARTITION_EXTENDED and
        partition.partition.number != -1):
        # The system of a btrfs partition can be replaced, with its @ subvolume, while keeping the others
        can_keep_subvolumes = partition.type == "btrfs" and "@" in partition.subvolumes
        dlg = PartitionDialog(partition.path,
                              row[IDX_PART_MOUNT_AS],
                              partition.format_as,
                              partition.keep_subvolumes,
                              can_keep_subvolumes)
        response_is_ok, mount_as, format_as, keep_subvolumes = dlg.show()
        if response_is_ok:
            assign_mount_point(partition, mount_as, format_as, keep_subvolumes)

def assign_mount_point(partition, mount_point, filesystem, keep_subvolumes=False):
    # Assign it in the treeview
    model = installer.builder.get_object("treeview_disks").get_model()
    for disk in model:
        for part in disk.iterchildren():
            if partition == part[IDX_PART_OBJECT]:
                part[IDX_PART_MOUNT_AS] = mount_point
                part[IDX_PART_FORMAT_AS] = filesystem
                if keep_subvolumes:
                    part[IDX_PART_FORMAT_AS] = filesystem + " (new @)"
            elif mount_point == part[IDX_PART_MOUNT_AS]:
                part[IDX_PART_MOUNT_AS] = ""
                part[IDX_PART_FORMAT_AS] = ""
    # Assign it in our setup
    for part in installer.setup.partitions:
        if part == partition:
            partition.mount_as, partition.format_as, partition.keep_subvolumes = mount_point, filesystem, keep_subvolumes
        elif part.mount_as == mount_point:
            part.mount_as, part.format_as, part.keep_subvolumes = '', '', False
    installer.setup.partition_setup.auto_assigned.pop(mount_point, None)
    if mount_point == '/':
        auto_assign_mount_point(EFI_MOUNT_POINT, partition.partition.disk.device.path)
    installer.setup.print_setup()

def auto_assign_mount_point(mount_point, preferred_disk=None):
    # Pre-assign an existing partition to a mount point it was detected for,
    # as long as the user didn't make that choice already.
    auto_assigned = installer.setup.partition_setup.auto_assigned
    current = [p for p in installer.setup.partitions if p.mount_as == mount_point]
    if current and auto_assigned.get(mount_point) not in current:
        return
    candidates = [p for p in installer.setup.partitions if p.auto_mount_as == mount_point]
    on_preferred_disk = [p for p in candidates if p.partition.disk.device.path == preferred_disk]
    if current and not on_preferred_disk:
        return
    chosen = (on_preferred_disk or candidates or [None])[0]
    if chosen is None or chosen in current:
        return
    assign_mount_point(chosen, mount_point, '')
    auto_assigned[mount_point] = chosen

def partitions_popup_menu(widget, event):
    if event.button != 3: return
    model, iter = installer.builder.get_object("treeview_disks").get_selection().get_selected()
    if not iter: return
    partition = model.get_value(iter, IDX_PART_OBJECT)
    if not partition: return
    partition_type = model.get_value(iter, IDX_PART_TYPE)
    if (partition.partition.type == parted.PARTITION_EXTENDED or
        partition.partition.number == -1):
        return
    menu = Gtk.Menu()
    menuItem = Gtk.MenuItem(_("Edit"))
    menuItem.connect("activate", edit_partition_dialog, None, None)
    menu.append(menuItem)

    if partition.type in ('LUKS', 'LVM'):
        pass  # Editing it explains why it can't be assigned
    elif "swap" not in partition_type:
        menuItem = Gtk.SeparatorMenuItem()
        menu.append(menuItem)
        menuItem = Gtk.MenuItem(_("Assign to /"))
        menuItem.connect("activate", lambda w: assign_mount_point(partition, '/', 'ext4'))
        menu.append(menuItem)
        menuItem = Gtk.MenuItem(_("Assign to /home"))
        menuItem.connect("activate", lambda w: assign_mount_point(partition, '/home', ''))
        menu.append(menuItem)
        if installer.setup.gptonefi:
            menuItem = Gtk.SeparatorMenuItem()
            menu.append(menuItem)
            menuItem = Gtk.MenuItem(_("Assign to /boot/efi"))
            menuItem.connect("activate", lambda w: assign_mount_point(partition, EFI_MOUNT_POINT, ''))
            menu.append(menuItem)
    else:
        menuItem = Gtk.SeparatorMenuItem()
        menu.append(menuItem)
        menuItem = Gtk.MenuItem(_("Assign to swap"))
        menuItem.connect("activate", lambda w: assign_mount_point(partition, SWAP_MOUNT_POINT, ''))
        menu.append(menuItem)
    menu.show_all()
    menu.popup(None, None, None, None, 0, event.time)

def manually_edit_partitions(widget):
    """ Edit only known disks in gparted, selected one first """
    model, iter = installer.builder.get_object("treeview_disks").get_selection().get_selected()
    preferred = model[iter][-1] if iter else ''  # prefer disk currently selected and show it first in gparted
    disks = ' '.join(sorted((disk for disk,desc in model.disks), key=lambda disk: disk != preferred))
    os.system('umount ' + disks)  # umount disks (if possible) so gparted works out-of-the-box
    os.system('gparted {} &'.format(disks))

def build_grub_partitions():
    grub_model = Gtk.ListStore(str)
    preferred = ''
    if installer.setup.automated:
        preferred = installer.setup.disk
    else:
        try: preferred = [p.partition.disk.device.path for p in installer.setup.partitions if p.mount_as == '/'][0]
        except IndexError: pass
    devices = sorted(list(d[0] for d in installer.setup.partition_setup.disks) +
                     list([_f for _f in (p.name for p in installer.setup.partitions) if _f]),
                     key=lambda path: path != None and path != preferred)
    for p in devices: grub_model.append([p])
    installer.builder.get_object("combobox_grub").set_model(grub_model)
    installer.builder.get_object("combobox_grub").set_active(0)

class PartitionSetup(Gtk.TreeStore):
    def __init__(self):
        super(PartitionSetup, self).__init__(str,  # path
                                             str,  # type (fs)
                                             str,  # description (OS)
                                             str,  # format to
                                             str,  # mount point
                                             str,  # size
                                             str,  # free space
                                             object,  # partition object
                                             str)  # disk device path
        installer.setup.partitions = []
        installer.setup.partition_setup = self
        self.auto_assigned = {}
        self.html_disks, self.html_chunks = {}, defaultdict(list)

        os.system('mkdir -p ' + TMP_MOUNTPOINT)
        installer.setup.gptonefi = is_efi_supported()
        self.disks = get_disks()
        print('Disks: ', self.disks)
        already_done_full_disk_format = False
        for disk_path, disk_description in self.disks:
            # Get the device from parted
            try:
                print("    Analyzing path='%s' description='%s'" % (disk_path, disk_description))
                disk_device = parted.getDevice(disk_path)
                print("      - Found the device...")
            except Exception as detail:
                print("      - Found an issue while looking for the device: %s" % detail)
                continue
            # Get the partitions from parted
            try:
                disk = parted.Disk(disk_device)
                print("      - Found the disk...")
            except Exception as detail:
                print("      - Found an issue while looking for the disk: %s" % detail)
                if installer.setup.automated:
                    continue  # Automated installs already warn about all the data being deleted
                dialog = QuestionDialog(_("Installer"),
                                        _("No partition table was found on the hard drive: %s. Do you want the installer to create a set of partitions for you? Note: This will ERASE ALL DATA present on this disk.") % disk_description,
                                        None, installer.window)
                if not dialog: continue  # the user said No, skip this disk
                if __debug__:
                    print(" ## DEBUG MODE - NOT FORMATTING %s" % disk_path)
                    continue
                try:
                    installer.window.get_window().set_cursor(Gdk.Cursor.new(Gdk.CursorType.WATCH))
                    print("Performing a full disk format")
                    if not already_done_full_disk_format:
                        assign_mount_format = full_disk_format(disk_device)
                        already_done_full_disk_format = True
                    else:
                        full_disk_format(disk_device) # Format but don't assign mount points
                    installer.window.get_window().set_cursor(None)
                    print("Done full disk format")
                    disk = parted.Disk(disk_device)
                    print("Got disk!")
                except Exception as second_exception:
                    installer.window.get_window().set_cursor(None)
                    print("      - Found another issue while looking for the disk: %s" % detail)
                    continue # Something is wrong with this disk, skip it

            disk_name, disk_size = disk_names.get(disk_path, (disk_description, ''))
            disk_markup = '<span size="small" weight="bold">{}</span>'
            disk_iter = self.append(None, (disk_markup.format(GLib.markup_escape_text(disk_name)), '', '', '', '',
                                           disk_markup.format(GLib.markup_escape_text(disk_size)), '', None, disk_path))
            print("      - Looking at partitions...")
            free_space_partition = disk.getFreeSpacePartitions()
            print("           -> %d free space partitions" % len(free_space_partition))
            primary_partitions = disk.getPrimaryPartitions()
            print("           -> %d primary partitions" % len(primary_partitions))
            logical_partitions = disk.getLogicalPartitions()
            print("           -> %d logical partitions" % len(logical_partitions))

            # The RAID and LVM partitions are primary or logical ones, adding them would list them twice
            partition_set = tuple(free_space_partition + primary_partitions + logical_partitions)
            print("           -> set of %d partitions" % len(partition_set))

            partitions = []
            for partition in partition_set:
                part = Partition(partition)
                print(partition.path, part.size, part.raw_size)
                # skip ranges <5MB
                if part.raw_size > 5242880:
                    partitions.append(part)
                else:
                    print("skipping ", partition.path, part.raw_size)
            partitions = sorted(partitions, key=lambda part: part.partition.geometry.start)

            print("      - Found partitions...")
            try: # assign mount_as and format_as if disk was just auto-formatted
                for partition, (mount_as, format_as) in zip(partitions, assign_mount_format):
                    partition.mount_as = mount_as
                    partition.format_as = format_as
                del assign_mount_format
            except NameError: pass
            print("      - Iterating partitions...")
            # Needed to fix the 1% minimum Partition.size_percent
            sum_size_percent = sum(p.size_percent for p in partitions)
            for partition in partitions:
                print("        . Appending partition %s..." % partition.name)
                partition.size_percent = math.floor(partition.size_percent / sum_size_percent * 1000) / 10  # always rounded down
                installer.setup.partitions.append(partition)
                type_markup = '<span foreground="{}">{}</span>'.format(partition.color, partition.type)
                if partition.subvolumes:
                    type_markup += " (%s)" % GLib.markup_escape_text(", ".join(partition.subvolumes))
                if partition.encrypted_fs:
                    type_markup += " (%s)" % GLib.markup_escape_text(partition.encrypted_fs)
                self.append(disk_iter, (os.path.basename(partition.name),
                                        type_markup,
                                        partition.description,
                                        partition.format_as,
                                        partition.mount_as,
                                        partition.size,
                                        partition.free_space,
                                        partition,
                                        disk_path))

            print("      - Loading HTML view...")
            self.html_disks[disk_path] = DISK_TEMPLATE.format(PARTITIONS_HTML=''.join(PARTITION_TEMPLATE.format(p) for p in partitions))

    def get_html(self, disk):
        if disk in self.html_disks:
            return self.html_disks[disk]
        else:
            return ""

# Returns "" for traditional devices (/dev/sda1, /dev/sdb2..etc..)
# or "p" for devices using a "p" in their partition naming schemes (NVMe, eMMC..etc)
# for instance /dev/mmcblk0p1 or /dev/nvme0p1
def get_device_naming_scheme_prefix(device_name):
    if device_name[-1].isdigit():
        return "p"
    else:
        return ""

def is_laptop():
    # A system battery or a portable chassis (laptop, notebook, tablet, convertible...)
    for battery_type in glob.glob("/sys/class/power_supply/*/type"):
        try:
            with open(battery_type) as f:
                if f.read().strip() != "Battery":
                    continue
            scope = os.path.join(os.path.dirname(battery_type), "scope")
            if os.path.exists(scope):
                with open(scope) as f:
                    if f.read().strip() == "Device":  # e.g. a wireless mouse
                        continue
            return True
        except OSError:
            pass
    try:
        with open("/sys/class/dmi/id/chassis_type") as f:
            return int(f.read().strip()) in (8, 9, 10, 11, 14, 30, 31, 32)
    except (OSError, ValueError):
        return False

# No swapfile should take more than this share of the root filesystem: small disks keep their space
SWAPFILE_MAX_SHARE = 0.10

def get_disk_size_mb(path):
    return parted.getDevice(path).getLength('B') / (1024 * 1024)

def get_ram_mb():
    return int(getoutput("awk '/^MemTotal/{ print $2 }' /proc/meminfo")) / 1024

def get_swapfile_recommended_mb(ram_mb, total_mb, laptop):
    # Either large enough to hibernate (laptops with a large enough disk), or modest:
    # a swapfile too small to hibernate is no use at a large size.
    max_mb = SWAPFILE_MAX_SHARE * total_mb
    if laptop and ram_mb * 1.1 <= max_mb:
        size_mb = ram_mb * 1.1
    else:
        size_mb = min(math.sqrt(ram_mb / 1024) * 1024, max_mb)  # the square root of the memory in GB
    return max(256, int(size_mb // 100 * 100))

def get_swapfile_size_mb(path="/target"):
    stat = os.statvfs(path)
    return get_swapfile_recommended_mb(get_ram_mb(), stat.f_blocks * stat.f_frsize / (1024 * 1024), is_laptop())

def full_disk_format(device, create_boot=False):
    # If some LVM volumes use the selected device, remove them.
    try:
        output = subprocess.getoutput("pvs --reportformat json")
        data = json.loads(output)
        for volume in data["report"]:
            for pv in volume["pv"]:
                pv_name = pv["pv_name"]
                vg_name = pv["vg_name"]
                if pv_name.startswith(device.path) and vg_name != "":
                    print(f"LVM volume detected: {vg_name} on {pv_name}. Deleting it.")
                    os.system(f"vgremove -y {vg_name}")
    except Exception as e:
        print("Failed to detect LVM volumes!")
        print(e)
    # Disable swap in case a partition on this device is used as swap,
    # which would cause parted mklabel to fail.
    os.system("swapoff -a")
    # If the previous install failed some partitions will be mounted in /target, which also causes parted mklabel to fail. Unmount them.
    os.system("umount -R /target 2>/dev/null || true")
    # Create a default partition set up: GPT on every computer, BIOS or UEFI, as in Ubuntu
    return_code = os.system("parted -s %s mklabel gpt" % device.path)
    if return_code != 0:
        raise Exception(_("The partition table couldn't be written for %s. Restart the computer and try again.") % device.path)

    mkpart = (
        # (condition, mount_as, format_as, mkfs command, size_mib)
        # BIOS boot partition: GRUB keeps its core image in it, as a GPT disk has no room for it after the MBR
        (not installer.setup.gptonefi, None, None, None, 1),
        # EFI System Partition, 513 MiB as in Ubuntu. BIOS computers have one too, in case the disk is moved to a UEFI one
        (True, EFI_MOUNT_POINT, 'vfat', 'mkfs.vfat {} -F 32 ', 513),
        # boot
        (create_boot, '/boot', 'ext4', 'mkfs.ext4 -F {}', 2048),
        # root
        (True, '/', 'ext4', 'mkfs.ext4 -F {}', 0),
    )
    run_parted = lambda cmd: os.system('parted --script --align optimal {} {} ; sync'.format(device.path, cmd))
    start_mib = 1
    partition_number = 0
    partition_prefix = get_device_naming_scheme_prefix(device.path)
    for partition in mkpart:
        if partition[0]:
            partition_number = partition_number + 1
            if partition[1] == EFI_MOUNT_POINT:
                esp_number = partition_number
            mkfs = partition[3]
            size_mib = partition[4]
            end = '{}MiB'.format(start_mib + size_mib) if size_mib else '100%'
            if partition[1] == EFI_MOUNT_POINT:
                part_name = "EFI System Partition"
            else:
                part_name = ""
            # parted reads the quotes itself, so they must get through the shell: it would strip an empty name and split one with spaces
            mkpart_cmd = f"mkpart \"'{part_name}'\" {start_mib}MiB {end}"
            print(mkpart_cmd)
            run_parted(mkpart_cmd)
            partition_path = "%s%s%d" % (device.path, partition_prefix, partition_number)
            num_tries = 0
            while True:
                # Each parted invocation triggers a partition-table rescan;
                # udev briefly removes and recreates the device nodes. Wait
                # for it to finish or mkfs can race a vanishing node.
                os.system("udevadm settle 2>/dev/null")
                if os.path.exists(partition_path):
                    break
                if num_tries < 5:
                    num_tries += 1
                    print("Could not find %s, waiting 1s..." % partition_path)
                    os.system("sync")
                    time.sleep(1)
                else:
                    raise Exception(_("The partition %s could not be created. The installation will stop. Restart the computer and try again.") % partition_path)
            if mkfs is None:
                # The BIOS boot partition has no filesystem
                run_parted('set %d bios_grub on' % partition_number)
                start_mib += size_mib
                continue
            mkfs = mkfs.format(partition_path)
            print(mkfs)
            if os.system(mkfs) != 0:
                # A failed format must stop the installation here: if this is
                # tolerated, mounting fails silently and the file copy lands
                # in the live session's tmpfs until it fills up.
                raise Exception(_("The partition %s could not be formatted. The installation will stop. Restart the computer and try again.") % partition_path)
            start_mib += size_mib
    run_parted('set %d boot on' % esp_number)
    return ((i[1], i[2]) for i in mkpart if i[0] and i[3])  # the partitions with a filesystem


def to_human_readable(size):
    for unit in [' ', _('kB'), _('MB'), _('GB'), _('TB'), 'PB', 'EB', 'ZB', 'YB']:
        if size < 1000:
            return "{:.1f} {}".format(size, unit)
        size /= 1000

class Partition(object):
    format_as = ''
    mount_as = ''
    auto_mount_as = ''
    subvolumes = []
    keep_subvolumes = False  # a btrfs partition which keeps its subvolumes, except @, instead of being formatted
    encrypted_fs = ''  # the filesystem inside a LUKS partition which was unlocked

    def __init__(self, partition):
        assert partition.type not in (parted.PARTITION_METADATA, parted.PARTITION_EXTENDED)
        self.path = str(partition.path)

        print("              -> Building partition object for %s" % self.path)

        self.partition = partition
        self.length = partition.getLength()
        print("                  . length %d" % self.length)

        self.size_percent = max(1, round(80*self.length/partition.disk.device.getLength(), 1))
        print("                  . size_percent %d" % self.size_percent)

        self.size = to_human_readable(partition.getLength('B'))
        self.raw_size = partition.getLength('B')
        print("                  . size %s" % self.size)

        # if not normal partition with /dev/sdXN path, set its name to '' and discard it from model
        self.name = self.path if partition.number != -1 else ''
        print("                  . name %s" % self.name)

        try:
            self.type = partition.fileSystem.type
            for fs in ('swap', 'hfs', 'ufs'):  # normalize fs variations (parted.filesystem.fileSystemType.keys())
                if fs in self.type:
                    self.type = fs
            self.style = self.type
            print("                  . type %s" % self.type)
        except AttributeError:  # non-formatted partitions
            self.type = {
                parted.PARTITION_LVM: 'LVM',
                parted.PARTITION_SWAP: 'swap',
                parted.PARTITION_RAID: 'RAID',  # Empty space on Extended partition is recognized as this
                parted.PARTITION_PALO: 'PALO',
                parted.PARTITION_PREP: 'PReP',
                parted.PARTITION_LOGICAL: _('Logical partition'),
                parted.PARTITION_EXTENDED: _('Extended partition'),
                parted.PARTITION_FREESPACE: _('Free space'),
                parted.PARTITION_HPSERVICE: 'HP Service',
                parted.PARTITION_MSFT_RESERVED: 'MSFT Reserved',
            }.get(partition.type, _('Unknown'))
            self.style = {
                parted.PARTITION_SWAP: 'swap',
                parted.PARTITION_FREESPACE: 'freespace',
            }.get(partition.type, '')
            if self.type == _('Unknown'):
                filesystem = getoutput("blkid -p -s TYPE -o value %s" % self.path)
                if filesystem == 'LVM2_member':
                    self.type = 'LVM'
                    self.style = 'luks'
                elif filesystem == 'crypto_LUKS':
                    self.type = 'LUKS'
                    self.style = 'luks'
                    # Once unlocked, a device mapper device sits on the partition: show what it holds
                    holders = glob.glob("/sys/class/block/%s/holders/*" % os.path.basename(self.path))
                    if holders:
                        self.encrypted_fs = getoutput("blkid -p -s TYPE -o value /dev/%s" % os.path.basename(holders[0]))
            print("                  . type %s" % self.type)

        # The ESP flag is the partition type (GPT GUID or MBR 0xEF) on both label types,
        # unlike the 'boot' flag which is just the active bit on MBR disks.
        try:
            self.is_esp = partition.active and partition.getFlag(parted.PARTITION_ESP)
        except Exception as detail:
            print("Could not read partition flags for %s: %s" % (self.path, detail))
            self.is_esp = False
        if self.is_esp:
            print("                  . is an EFI System Partition")
            if installer.setup.gptonefi:
                self.auto_mount_as = EFI_MOUNT_POINT
        elif "swap" in self.type:
            self.auto_mount_as = SWAP_MOUNT_POINT

        # identify partition's description and used space
        try:
            print("                  . About to mount it...")
            os.system('mount --read-only {} {}'.format(self.path, TMP_MOUNTPOINT))
            size, free, self.used_percent, mount_point = getoutput("df {0} | grep '^{0}' | awk '{{print $2,$4,$5,$6}}' | tail -1".format(self.path)).split(None, 3)
            self.raw_size = int(size)*1024
            print("                  . size %s, free %s, self.used_percent %s, mount_point %s" % (size, free, self.used_percent, mount_point))
        except ValueError:
            print("                  . value error!")
            if "swap" in self.type:
                self.os_fs_info, self.description, self.free_space, self.used_percent = ': '+self.type, 'swap', '', 0
            elif self.is_esp:
                self.os_fs_info, self.description, self.free_space, self.used_percent = ': '+self.type, 'EFI System Partition', '', 0
            else:
                print('WARNING: Partition {} or type {} failed to mount!'.format(self.path, partition.type))
                self.os_fs_info, self.description, self.free_space, self.used_percent = ': '+self.type, '', '', 0
            print("                  . self.os_fs_info %s, self.description %s, self.free_space %s, self.used_percent %s" % (self.os_fs_info, self.description, self.free_space, self.used_percent))
        else:
            print("                  . About to find more about it...")
            self.size = to_human_readable(int(size)*1024)  # for mountable partitions, more accurate than the getLength size above
            self.free_space = to_human_readable(int(free)*1024)  # df returns values in 1024B-blocks by default
            self.used_percent = self.used_percent.strip('%') or 0
            description = ''
            if self.is_esp:
                description = 'EFI System Partition'
            elif path_exists(mount_point, 'etc/linuxmint/info'):
                description = getoutput("cat %s/etc/linuxmint/info | grep GRUB_TITLE" % mount_point).replace('GRUB_TITLE', '').replace('=', '').replace('"', '').strip()
            elif path_exists(mount_point, 'Windows/servicing/Version'):
                description = 'Windows ' + {
                    '6.4':'10',
                    '6.3':'8.1',
                    '6.2':'8',
                    '6.1':'7',
                    '6.0':'Vista',
                    '5.2':'XP Pro x64',
                    '5.1':'XP',
                    '5.0':'2000',
                    '4.9':'ME',
                    '4.1':'98',
                    '4.0':'95',
                }.get(getoutput('ls {}/Windows/servicing/Version'.format(mount_point))[:3], '')
            elif path_exists(mount_point, 'Boot/BCD'):
                description = 'Windows bootloader/recovery'
            elif path_exists(mount_point, 'Windows/System32'):
                description = 'Windows'
            elif self.type == 'hfs' and path_exists(mount_point, 'System/Library/CoreServices/SystemVersion.plist'):
                description = 'Mac OS X'
            elif path_exists(mount_point, 'etc/'):
                description = getoutput("su -c '{{ . {0}/etc/lsb-release && echo $DISTRIB_DESCRIPTION; }} || \
                                                {{ . {0}/etc/os-release && echo $PRETTY_NAME; }}' mint".format(mount_point)) or 'Unix'
            self.description = description
            if self.type == 'btrfs':
                # Find the top subvolumes, such as @ and @home (not the ones nested in them).
                subvolumes = []
                for line in getoutput("btrfs subvolume list %s" % TMP_MOUNTPOINT).split("\n"):
                    # That command prints one line per subvolume, ending with its path: "ID 256 gen 12 top level 5 path @home"
                    match = re.search(r" path (.+)$", line)
                    if match and "/" not in match.group(1):
                        subvolumes.append(match.group(1))
                self.subvolumes = sorted(subvolumes)
            self.os_fs_info = ': {0.description} ({0.type}; {0.size}; {0.free_space})'.format(self) if description else ': ' + self.type
            print("                  . self.description %s self.os_fs_info %s" % (self.description, self.os_fs_info))
        finally:
            print("                  . umounting it")
            os.system('umount ' + TMP_MOUNTPOINT + ' 2>/dev/null')
            print("                  . done")

        self.html_name = self.name.split('/')[-1]
        self.html_description = self.description
        if (self.size_percent < 10 and len(self.description) > 5):
            self.html_description = "%s..." % self.description[0:5]
        if (self.size_percent < 5):
            #Not enough space, don't write the name
            self.html_name = ""
            self.html_description = ""

        self.color = {
            # colors approximately from gparted (find matching set in usr/share/disk-partitions.html)
            'btrfs': '#636363',
            'exfat': '#47872a',
            'ext2':  '#2582a0',
            'ext3':  '#2582a0',
            'ext4':  '#21619e',
            'fat16': '#47872a',
            'fat32': '#47872a',
            'hfs':   '#636363',
            'jfs':   '#636363',
            'swap':  '#be3a37',
            'LUKS':  '#625b81',
            'LVM':   '#625b81',
            'ntfs':  '#66a6a8',
            'reiserfs': '#636363',
            'ufs':   '#636363',
            'xfs':   '#636363',
            'zfs':   '#636363',
            parted.PARTITION_EXTENDED: '#a9a9a9',
        }.get(self.type, '#a9a9a9')

    def print_partition(self):
        print("Device: %s, format as: %s, mount as: %s" % (self.path, self.format_as, self.mount_as))


class PartitionDialog(object):
    def __init__(self, path, mount_as, format_as, keep_subvolumes, can_keep_subvolumes):
        glade_file = RESOURCE_DIR + 'interface.ui'
        self.builder = Gtk.Builder()
        self.builder.add_from_file(glade_file)
        self.window = self.builder.get_object("dialog")
        self.window.set_title(_("Edit partition"))
        self.builder.get_object("label_partition").set_markup("<b>%s</b>" % _("Device:"))
        self.builder.get_object("label_partition_value").set_label(path)
        self.builder.get_object("label_use_as").set_markup(_("Format:"))
        self.builder.get_object("label_mount_point").set_markup(_("Mount point:"))
        self.builder.get_object("label_mount_hint").set_label(_("Leave this field empty if you don't want this partition to be mounted."))
        self.builder.get_object("label_format_hint").set_label(_("Leave this field empty if you don't want this partition to be formatted."))
        self.builder.get_object("label_ext4_hint").set_label(_("If you are not sure which format to use, choose ext4."))
        self.builder.get_object("button_cancel").set_label(_("Cancel"))
        self.builder.get_object("button_ok").set_label(_("OK"))
        # Build supported filesystems list: what is shown, the filesystem and whether the subvolumes are kept
        model = Gtk.ListStore(str, str, bool)
        model.append(["", "", False])
        for fs in ["ext4", "ext3", "ext2", "btrfs", "jfs", "xfs", "fat", "vfat"]:
            if os.path.exists(f"/usr/bin/mkfs.{fs}") or os.path.exists(f"/usr/sbin/mkfs.{fs}"):
                model.append([fs, fs, False])
                if fs == "btrfs" and can_keep_subvolumes:
                    model.append([_("btrfs (preserve subvolumes except @)"), "btrfs", True])
        model.append(["swap", "swap", False])
        self.builder.get_object("combobox_use_as").set_model(model)
        for index, row in enumerate(model):
            if row[1] == format_as and row[2] == keep_subvolumes:
                self.builder.get_object("combobox_use_as").set_active(index)
                break
        # Build list of pre-provided mountpoints
        combobox = self.builder.get_object("comboboxentry_mount_point")
        model = Gtk.ListStore(str, str)
        for i in ["", "/", "/home", "/boot", "/boot/efi", "/tmp", "swap"]:
            model.append(["", i])
        combobox.set_model(model)
        combobox.set_entry_text_column(1)
        combobox.set_id_column(1)
        combobox.get_child().set_text(mount_as)

    def show(self):
        response = self.window.run()
        w = self.builder.get_object("comboboxentry_mount_point")
        mount_as = w.get_child().get_text().strip()
        w = self.builder.get_object("combobox_use_as")
        format_as = w.get_model()[w.get_active()][1]
        keep_subvolumes = w.get_model()[w.get_active()][2]
        self.window.destroy()
        if response in (Gtk.ResponseType.YES, Gtk.ResponseType.APPLY, Gtk.ResponseType.OK, Gtk.ResponseType.ACCEPT):
            response_is_ok = True
        else:
            response_is_ok = False
        return response_is_ok, mount_as, format_as, keep_subvolumes
