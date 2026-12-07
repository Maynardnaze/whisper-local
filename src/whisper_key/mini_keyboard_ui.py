# mini_keyboard_ui.py
# Standalone live mini keyboard reference and explicit validate/upload workflow.
# Tk stays on the main thread; file and CLI workers communicate only via queues.
import threading
from queue import Empty

from .mini_keyboard import friendly
from .mini_keyboard_service import Session, MappingWatcher


class Window:
    def __init__(self, root, settings, controller):
        import tkinter as tk
        from tkinter import ttk
        self.root, self.settings, self.controller = root, settings, controller
        self.session = Session(controller)
        self.stop = threading.Event()
        self.closed = False
        self.snapshot = None
        self.error = ''
        self.labels = settings.get('labels', {})
        if not isinstance(self.labels, dict):
            self.labels = {}
        self.labels = {k: v[:120] for k, v in self.labels.items() if isinstance(k, str) and isinstance(v, str)}
        root.title('Whisper Local — Mini keyboard')
        root.geometry('980x720')
        root.minsize(700, 500)
        self.source = ttk.Label(root, text='Choose a mapping file in Settings → Mini Keyboard', wraplength=920)
        self.source.pack(fill='x', padx=12, pady=6)
        self.state = ttk.Label(root, text='Hardware state unknown', wraplength=920)
        self.state.pack(fill='x', padx=12)
        self.notice = ttk.Label(root, text='', wraplength=920)
        self.notice.pack(fill='x', padx=12, pady=4)
        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill='both', expand=True, padx=12, pady=6)
        actions = ttk.Frame(root)
        actions.pack(fill='x', padx=12, pady=6)
        self.validate_button = ttk.Button(actions, text='Validate', command=lambda: self.start('validate'), state='disabled')
        self.validate_button.pack(side='left')
        self.upload_button = ttk.Button(actions, text='Upload…', command=lambda: self.start('prepare'), state='disabled')
        self.upload_button.pack(side='left', padx=8)
        ttk.Button(actions, text='Settings…', command=open_settings).pack(side='right')
        ttk.Label(root, text=controller.tool.description, wraplength=920).pack(fill='x', padx=12)
        ttk.Label(root, text='Layer tabs are a reference, NOT the active hardware layer. Labels do not prove a helper is running.\n'
                  'Only app-managed uploads are tracked. External uploads cannot be detected; no hardware readback is available.',
                  wraplength=920).pack(fill='x', padx=12, pady=8)
        root.protocol('WM_DELETE_WINDOW', self.close)

    def watch(self, path):
        watcher = MappingWatcher(path)
        def work():
            while not self.stop.is_set():
                if watcher.poll():
                    self.session.events.put(('mapping', watcher.snapshot, watcher.error))
                self.stop.wait(0.2)
        threading.Thread(target=work, name='mini-keyboard-watch', daemon=True).start()

    def accept_mapping(self, snapshot, error):
        self.error = error
        if snapshot is not None and (self.snapshot is None or self.snapshot.fingerprint != snapshot.fingerprint):
            self.snapshot = snapshot
            self.render(snapshot)
        self.refresh_state()
        self.buttons()

    def refresh_state(self):
        if self.snapshot:
            snap = self.snapshot
            self.source.configure(text=f'{snap.path}\nSHA256: {snap.fingerprint}')
            self.state.configure(text=('WARNING: ' + self.error + '\nShowing LAST VALID layout, not current file content. '
                                       'Current file is not validated or claimed uploaded.' if self.error else
                                       self.controller.status(snap)))
        elif self.error:
            self.state.configure(text='WARNING: ' + self.error + '\nHardware state unknown')

    def render(self, snapshot):
        from tkinter import ttk
        try:
            selected = self.notebook.index(self.notebook.select())
        except Exception:
            selected = 0
        for child in self.notebook.winfo_children():
            child.destroy()
        for index, layer in enumerate(snapshot.layers):
            tab = ttk.Frame(self.notebook)
            self.notebook.add(tab, text=f'Layer {index + 1}')
            side = knob_side(snapshot.orientation)
            ttk.Label(tab, text=f'{snapshot.orientation} orientation — knobs {side}; normal dimensions '
                      f'{snapshot.rows} × {snapshot.columns}', wraplength=900).pack(fill='x', padx=8, pady=8)
            layout = ttk.Frame(tab)
            layout.pack(fill='both', expand=True, padx=8)
            keys = ttk.Frame(layout)
            knobs = ttk.Frame(layout)
            key_position = {'right': (0, 0), 'left': (0, 1), 'bottom': (0, 0), 'top': (1, 0)}[side]
            knob_position = {'right': (0, 1), 'left': (0, 0), 'bottom': (1, 0), 'top': (0, 0)}[side]
            keys.grid(row=key_position[0], column=key_position[1], padx=4, pady=4, sticky='n')
            knobs.grid(row=knob_position[0], column=knob_position[1], padx=4, pady=4, sticky='n')
            for row, values in enumerate(layer.buttons):
                for column, chord in enumerate(values):
                    ttk.Label(keys, text=f'{friendly(chord, self.labels)}\n[{chord}]',
                              relief='ridge', padding=8, wraplength=144,
                              anchor='center', justify='center').grid(row=row, column=column, padx=2, pady=2, sticky='nsew')
            # The YAML button matrix and knob ordering are already in the chosen
            # orientation; rotating them again would silently mislabel positions.
            for number, knob in enumerate(layer.knobs):
                text = '\n'.join(f'{direction}: {friendly(chord, self.labels)} [{chord}]'
                                 for direction, chord in zip(('CCW', 'Press', 'CW'), knob))
                ttk.Label(knobs, text=f'Knob {number + 1}\n{text}', relief='groove', padding=8,
                          wraplength=200).grid(row=number if side in ('left', 'right') else 0,
                                               column=0 if side in ('left', 'right') else number, padx=2, pady=2)
        self.notebook.select(min(selected, len(snapshot.layers) - 1))

    def buttons(self):
        state = 'normal' if self.snapshot and not self.error and not self.session.busy else 'disabled'
        self.validate_button.configure(state=state)
        self.upload_button.configure(state=state)

    def start(self, operation):
        if not self.closed and self.snapshot and not self.error and self.session.submit(operation, self.snapshot):
            self.notice.configure(text='Validating snapshot…')
            self.buttons()

    def poll(self):
        from tkinter import messagebox
        if self.closed:
            return
        while not self.closed:
            try:
                event, snapshot, result = self.session.events.get_nowait()
            except Empty:
                break
            if event == 'mapping':
                self.accept_mapping(snapshot, result)
                continue
            self.session.complete()
            if event == 'prepared':
                self.notice.configure(text='Snapshot validated. Awaiting explicit upload confirmation.')
                confirmed = messagebox.askyesno('Upload all configured mini keyboard layers?',
                                       confirmation(snapshot, self.controller.tool.description),
                                       parent=self.root, icon='warning', default='no')
                if self.closed:
                    return
                if confirmed:
                    self.session.submit('upload', snapshot, confirmed=True)
                    self.notice.configure(text='Uploading confirmed snapshot…')
                else:
                    self.notice.configure(text='Upload canceled. No upload command was launched.')
            elif event == 'uploaded':
                self.notice.configure(text='Upload reported successful — no hardware readback.\n' + result)
            elif event == 'validated':
                self.notice.configure(text=f'Validated snapshot {snapshot.fingerprint[:16]}…\n{result}')
            else:
                self.notice.configure(text='Operation failed: ' + result)
            self.refresh_state()
            self.buttons()
        if not self.closed:
            self.root.after(100, self.poll)

    def close(self):
        self.closed = True
        self.stop.set()
        self.session.close()
        self.root.destroy()


def open_settings():
    import subprocess
    from .utils import build_relaunch_command
    subprocess.Popen(build_relaunch_command() + ['--settings'], shell=False)


def run_window():
    from .platform import instance_lock
    # Never use the main guard: it deliberately terminates an existing instance.
    handle = instance_lock.acquire_lock('WhisperLocalMiniKeyboard')
    if handle is None:
        return
    try:
        import tkinter as tk
        from tkinter import messagebox

        from .config_manager import ConfigManager
        from .mini_keyboard_cli import Tool
        from .mini_keyboard_service import Controller, ReceiptStore, default_receipt_path
        settings = ConfigManager(quiet=True).config.get('mini_keyboard', {})
        root = tk.Tk()
        try:
            tool = Tool(settings.get('tool_path', ''))
        except ValueError as exc:
            messagebox.showerror('Mini keyboard tool settings', str(exc), parent=root)
            root.destroy()
            return
        receipts = ReceiptStore(default_receipt_path())
        window = Window(root, settings, Controller(tool, receipts))
        path = settings.get('mapping_path', '')
        if path:
            window.watch(path)
        window.poll()
        root.mainloop()
    finally:
        instance_lock.release_lock(handle)


def knob_side(orientation):
    return {'normal': 'right', 'upsidedown': 'left', 'clockwise': 'bottom',
            'counterclockwise': 'top'}[orientation]


def confirmation(snapshot, tool_description):
    return (f'Upload all configured layers to the connected mini keyboard?\n'
            'Omitted layers may remain unchanged; this is not a full reset.\n\n'
            f'File: {snapshot.path}\nSHA256: {snapshot.fingerprint}\n'
            f'Dimensions (normal): {snapshot.rows} × {snapshot.columns}; '
            f'{snapshot.knob_count} knobs; {len(snapshot.layers)} layers\n'
            f'Orientation: {snapshot.orientation}\nTool: {tool_description}\n\n'
            'This uploads the exact validated snapshot shown here, even if the file changes.\n'
            'The tool has no hardware readback. A successful exit is not a physical key test.')
