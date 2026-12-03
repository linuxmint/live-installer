
import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk

ACCEPT_RESPONSES = (Gtk.ResponseType.YES, Gtk.ResponseType.APPLY, Gtk.ResponseType.OK, Gtk.ResponseType.ACCEPT)

def main_window():
    ''' The installer window, which the dialogs belong to '''
    for window in Gtk.Window.list_toplevels():
        if window.get_visible() and not isinstance(window, Gtk.Dialog):
            return window
    return None

class Dialog(Gtk.MessageDialog):
    def __init__(self, style, buttons, title, text, text2=None, parent=None):
        if parent is None:
            parent = main_window()  # without a parent window, the focus isn't given back when the dialog closes
        self.parent_window = parent
        Gtk.MessageDialog.__init__(self, parent, 0, style, buttons)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_icon_name("live-installer")
        self.set_title(title)
        self.set_markup(text)
        self.desc = text[:30] + ' ...' if len(text) > 30 else text
        if text2: self.format_secondary_markup(text2)
        if parent:
            self.set_transient_for(parent)
            self.set_modal(True)

    def finish(self):
        self.destroy()
        if self.parent_window is not None:
            self.parent_window.present()

    def show(self, callback=None):
        ''' With a callback, the dialog isn't modal and its answer is passed to the callback '''
        if callback is not None:
            def on_response(dialog, response):
                self.finish()
                callback(response in ACCEPT_RESPONSES)
            self.set_modal(False)
            self.connect("response", on_response)
            self.present()
            return None
        try:
            return self.run() in ACCEPT_RESPONSES
        finally:
            self.finish()

def MessageDialog(*args):
    dialog = Dialog(Gtk.MessageType.INFO, Gtk.ButtonsType.NONE, *args)
    dialog.add_button(_("OK"), Gtk.ResponseType.OK)
    return dialog.show()

def QuestionDialog(*args, callback=None):
    dialog = Dialog(Gtk.MessageType.QUESTION, Gtk.ButtonsType.NONE, *args)
    dialog.add_button(_("No"), Gtk.ResponseType.NO)
    dialog.add_button(_("Yes"), Gtk.ResponseType.YES)
    return dialog.show(callback)

def WarningDialog(*args):
    dialog = Dialog(Gtk.MessageType.WARNING, Gtk.ButtonsType.NONE, *args)
    dialog.add_button(_("OK"), Gtk.ResponseType.OK)
    return dialog.show()

def ErrorDialog(*args):
    dialog = Dialog(Gtk.MessageType.ERROR, Gtk.ButtonsType.NONE, *args)
    dialog.add_button(_("OK"), Gtk.ResponseType.OK)
    return dialog.show()

def ConfirmDialog(title, text, text2, ok_label, cancel_label, style=Gtk.MessageType.WARNING):
    dialog = Dialog(style, Gtk.ButtonsType.NONE, title, text, text2)
    dialog.add_button(cancel_label, Gtk.ResponseType.CANCEL)
    dialog.add_button(ok_label, Gtk.ResponseType.OK)
    return dialog.show()
