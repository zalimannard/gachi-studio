#!/usr/bin/env python3
from dataclasses import replace
from pathlib import Path
from threading import Thread
import copy
import sys

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from audio import Asset, Project, RATE, fast_stem, frames, uid
from demo import demo
from pack import PAGE, SOUNDS, stock
from player import Player
from separation import neural_stem
from timeline import Timeline, stamp

MEDIA = ('wav','mp3','flac','ogg','opus','m4a','aac','aiff','wma','mp4','mkv','webm','mov')
LEGACY_DEMO = {'buddy', 'come', 'count'}


def box(vertical=False, spacing=8, margin=0):
    w = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL, spacing=spacing)
    w.set_margin_start(margin)
    w.set_margin_end(margin)
    w.set_margin_top(margin)
    w.set_margin_bottom(margin)
    return w


def label(text='', style=None, expand=False):
    w = Gtk.Label(label=text, xalign=0, hexpand=expand, ellipsize=Pango.EllipsizeMode.END)
    if style:
        w.add_css_class(style)
    return w


def btn(text, fn, icon=None, tip=None, primary=False):
    w = Gtk.Button.new_from_icon_name(icon) if icon else Gtk.Button(label=text)
    w.set_tooltip_text(tip or text)
    if primary:
        w.add_css_class('suggested-action')
    w.connect('clicked', lambda *_: fn())
    return w


def number(low, high, step, digits):
    w = Gtk.SpinButton.new_with_range(low, high, step)
    w.set_digits(digits)
    w.set_numeric(True)
    w.set_width_chars(5)
    w.set_alignment(.5)
    w.set_update_policy(Gtk.SpinButtonUpdatePolicy.IF_VALID)
    return w


class Studio(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title='Gachi Studio', default_width=1220, default_height=760)
        self.p = demo()
        self.path = None
        self.dirty = False
        self.undo_stack, self.redo_stack = [], []
        self.selected = self.p.clips[0].id
        self.frame = 0
        self.demo_open = True
        self.previewing = self.in_job = self.closing = self.refreshing = False
        self.bank_signature = None
        self.player = Player(self.on_tick, self.on_stop, self.error)
        self.actions(app)
        self.build()
        self.refresh()
        self.note('Пробел — слушать демо. Перетащите фразу на таймлайн, чтобы добавить её в ремикс.')
        self.connect('close-request', self.close_request)
        self.timeline.add_tick_callback(self.first_fit)

    def first_fit(self, area, clock):
        if area.get_width() < 60:
            return True
        area.fit()
        area.grab_focus()
        return False

    def actions(self, app):
        for name, fn, shortcut in [
            ('new',self.new_project,'<Primary>n'),('open',self.open_project,'<Primary><Shift>o'),
            ('song',self.open_song,'<Primary>o'),('save',self.save_project,'<Primary>s'),
            ('save-as',lambda: self.save_project(True),'<Primary><Shift>s'),('export',self.export,'<Primary>e'),
            ('demo',self.load_demo,None),('undo',self.undo,'<Primary>z'),('redo',self.redo,'<Primary><Shift>z'),
            ('duplicate',self.duplicate,'<Primary>d'),('fast',lambda: self.prepare('fast'),None),
            ('neural',lambda: self.prepare('neural'),None),('stem',self.import_stem,None),
            ('pack',self.add_pack,None),('catalog',self.catalog,None)]:
            action = Gio.SimpleAction.new(name,None)
            action.connect('activate', lambda a, param, handler=fn: handler() if not self.in_job else None)
            self.add_action(action)
            if shortcut:
                app.set_accels_for_action('win.'+name,[shortcut])
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect('key-pressed',self.key_pressed)
        self.add_controller(keys)

    def key_pressed(self, ctrl, key, keycode, state):
        if self.in_job or self.get_visible_dialog() or state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        focus = self.get_focus()
        if focus and (isinstance(focus,Gtk.Editable) or focus.get_ancestor(Gtk.SpinButton)):
            return False
        actions = {Gdk.KEY_space:self.toggle, Gdk.KEY_Delete:self.delete, Gdk.KEY_Home:lambda: self.seek(0.)}
        if key in actions:
            actions[key]()
            return True
        return False

    def menu(self, title, entries, icon=None):
        menu = Gio.Menu()
        for name, action in entries:
            menu.append(name, 'win.'+action)
        w = Gtk.MenuButton(menu_model=menu, tooltip_text=title)
        if icon:
            w.set_icon_name(icon)
        else:
            w.set_label(title)
        return w

    def build(self):
        view = Adw.ToolbarView()
        self.set_content(view)
        header = Adw.HeaderBar()
        self.heading = Adw.WindowTitle(title='Gachi Studio')
        header.set_title_widget(self.heading)
        header.pack_start(btn('Открыть трек',self.open_song))
        header.pack_end(self.menu('Проект',[
            ('Новый проект','new'),('Открыть проект…','open'),('Сохранить как…','save-as'),
            ('Открыть демопроект','demo'),('Отменить','undo'),('Повторить','redo')], 'open-menu-symbolic'))
        header.pack_end(btn('Экспорт WAV',self.export,primary=True))
        header.pack_end(btn('Сохранить проект',self.save_project,'document-save-symbolic'))
        view.add_top_bar(header)
        page = box(vertical=True,spacing=0)
        view.set_content(page)
        body = box(spacing=0)
        body.set_vexpand(True)
        page.append(body)
        lib = box(True,9,12)
        lib.set_hexpand(False)
        lib.set_size_request(230,-1)
        body.append(lib)
        body.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))
        lib.append(label('Библиотека фраз','heading'))
        self.filter = Gtk.SearchEntry(placeholder_text='Поиск фразы')
        self.filter.connect('search-changed',lambda *_: self.filter_items())
        lib.append(self.filter)
        self.samples = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE, activate_on_single_click=False)
        self.samples.add_css_class('navigation-sidebar')
        self.samples.connect('row-selected',lambda *_: self.bank_controls())
        self.samples.connect('row-activated',lambda _l,row: self.insert(row.key,self.timeline.quantize(self.frame/RATE)))
        sample_scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER, child=self.samples)
        lib.append(sample_scroll)
        sample_actions = box(spacing=6)
        self.listen_btn = btn('Прослушать фразу',self.listen_sample,'media-playback-start-symbolic')
        self.add_btn = btn('На таймлайн',self.insert_current)
        self.add_btn.set_hexpand(True)
        sample_actions.append(self.listen_btn)
        sample_actions.append(self.add_btn)
        lib.append(sample_actions)
        lib.append(btn('Импорт фраз…',self.import_samples))
        lib.append(self.menu('Gachi-пак',[('Добавить встроенные фразы','pack'),('Открыть каталог','catalog')]))

        center = box(True,9,12)
        center.set_hexpand(True)
        body.append(center)
        transport = box(spacing=5)
        self.play_btn = btn('Играть',self.toggle,'media-playback-start-symbolic','Играть / пауза (пробел)',True)
        transport.append(self.play_btn)
        transport.append(btn('В начало',lambda: self.seek(0.),'media-skip-backward-symbolic'))
        self.clock = label('00:00.000','monospace',True)
        self.clock.add_css_class('title-3')
        self.clock.set_margin_start(6)
        transport.append(self.clock)
        transport.append(label('Сетка','dim-label'))
        self.grid = Gtk.DropDown.new_from_strings(['Выкл.','1/4','1/8','1/16'])
        self.grid.connect('notify::selected',lambda *_: setattr(self.timeline,'snap',[0.,1.,.5,.25][self.grid.get_selected()]))
        transport.append(self.grid)
        self.bpm = number(30,300,1,1)
        self.bpm.connect('value-changed',lambda *_: self.update_song_value('bpm',self.bpm))
        transport.append(self.bpm)
        transport.append(label('BPM','dim-label'))
        controls = box(spacing=0)
        controls.add_css_class('linked')
        self.timeline = Timeline(self)
        for text, icon, fn in [
            ('Уменьшить','zoom-out-symbolic',lambda: self.timeline.zoom(.67)),
            ('Увеличить','zoom-in-symbolic',lambda: self.timeline.zoom(1.5)),
            ('Весь проект','zoom-fit-best-symbolic',self.timeline.fit)]:
            controls.append(btn(text,fn,icon))
        transport.append(controls)
        center.append(transport)
        self.scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER, min_content_height=180)
        self.scroll.set_child(self.timeline)
        timeline_frame = Gtk.Frame(child=self.scroll, vexpand=True)
        center.append(timeline_frame)
        self.hscroll = Gtk.Scrollbar(orientation=Gtk.Orientation.HORIZONTAL,adjustment=self.timeline.adjust)
        center.append(self.hscroll)

        modes = box(spacing=6)
        center.append(modes)
        group = box(spacing=0)
        group.add_css_class('linked')
        self.orig = Gtk.ToggleButton(label='С голосом')
        self.inst = Gtk.ToggleButton(label='Без голоса')
        for w,mode in [(self.orig,False),(self.inst,True)]:
            w.connect('clicked', lambda _,v=mode: self.set_mode(v))
            w.set_tooltip_text('С позиции курсора до следующей метки')
            group.append(w)
        modes.append(group)
        self.stem_menu = self.menu('Минус',[
            ('Ослабить вокал стереофильтром','fast'),('Отделить вокал нейросетью…','neural'),
            ('Загрузить готовый минус…','stem')])
        modes.append(self.stem_menu)
        spacer = label('',expand=True)
        modes.append(spacer)
        modes.append(label('Музыка, дБ','dim-label'))
        self.music = number(-60,12,1,1)
        self.music.connect('value-changed',lambda *_: self.update_song_value('music_db',self.music))
        modes.append(self.music)

        card = box(True,6,10)
        rim = Gtk.Frame(child=card)
        center.append(rim)
        line = box(spacing=5)
        self.clip_title = label('','heading',True)
        line.append(self.clip_title)
        self.dup_btn = btn('Дублировать фразу',self.duplicate,'edit-copy-symbolic')
        self.del_btn = btn('Удалить фразу',self.delete,'user-trash-symbolic')
        line.append(self.dup_btn)
        line.append(self.del_btn)
        card.append(line)
        params = Gtk.Grid(column_spacing=12,row_spacing=5,column_homogeneous=True)
        self.fields = {}
        for i,(key,title,lo,hi,digits,step) in enumerate([
            ('start','Позиция, с',0,86400,3,.05),('duration','Длина, с',.001,3600,3,.05),
            ('gain','Громкость, дБ',-60,12,1,1),('trim_in','Обрезка от, с',0,86400,3,.01),
            ('trim_out','Обрезка до, с',.001,86400,3,.01),('pitch','Высота, пт',-24,24,1,1)]):
            cell = box(spacing=4)
            cell.append(label(title,'dim-label',True))
            spin = number(lo,hi,step,digits)
            spin.connect('value-changed',lambda _,k=key: self.apply_field(k))
            cell.append(spin)
            self.fields[key] = spin
            params.attach(cell,i%3,i//3,1,1)
        card.append(params)
        self.status = label('','caption')
        self.status.set_margin_start(14)
        self.status.set_margin_end(14)
        self.status.set_margin_bottom(7)
        page.append(self.status)

    def note(self, message):
        self.status.set_text(message)
        self.status.set_tooltip_text(message)

    def ask(self, title, body, responses, default, callback):
        dialog = Adw.AlertDialog(heading=title,body=body)
        for key,text in responses:
            dialog.add_response(key,text)
        dialog.set_close_response('cancel')
        dialog.set_default_response(default)
        dialog.connect('response', lambda _,key: callback(key))
        dialog.present(self)

    def error(self, msg):
        self.ask('Не удалось выполнить действие',str(msg),[('cancel','Закрыть')],'cancel',lambda _:None)

    def work(self, title, fn, done):
        if self.in_job:
            return
        self.player.stop()
        self.in_job = True
        dialog = Adw.Dialog(title=title,content_width=350,can_close=False)
        content = box(True,12,20)
        content.append(label(title,'heading'))
        progress = Gtk.ProgressBar()
        content.append(progress)
        dialog.set_child(content)
        dialog.present(self)
        progress.pulse()
        def finish(result, error):
            dialog.force_close()
            self.in_job = False
            if error is not None:
                self.error(error)
            else:
                done(result)
            return GLib.SOURCE_REMOVE
        def report(n):
            GLib.idle_add(progress.set_fraction, min(1.,max(0.,n/100)))
        def run():
            try:
                result = fn(report)
            except Exception as exc:
                GLib.idle_add(finish,None,str(exc))
            else:
                GLib.idle_add(finish,result,None)
        Thread(target=run, daemon=True).start()

    def choose(self, title, types, done, *, multiple=False, save_as=None):
        dialog = Gtk.FileDialog(title=title, modal=True)
        filters = Gio.ListStore.new(Gtk.FileFilter)
        kind = Gtk.FileFilter()
        kind.set_name('Аудио и видео' if types == MEDIA else ('Проект Gachi Studio' if types == ('gachi',) else 'WAV'))
        for suffix in types:
            kind.add_suffix(suffix)
        filters.append(kind)
        any_file = Gtk.FileFilter()
        any_file.set_name('Все файлы')
        any_file.add_pattern('*')
        filters.append(any_file)
        dialog.set_filters(filters)
        dialog.set_default_filter(kind)
        if save_as is not None:
            path = Path(save_as)
            if path.is_absolute():
                dialog.set_initial_folder(Gio.File.new_for_path(str(path.parent)))
            dialog.set_initial_name(path.name)
            start, finish = dialog.save, dialog.save_finish
        elif multiple:
            start, finish = dialog.open_multiple, dialog.open_multiple_finish
        else:
            start, finish = dialog.open, dialog.open_finish
        def chosen(source, result):
            try:
                selected = finish(result)
            except GLib.Error as exc:
                if not exc.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED) and not exc.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                    self.error(exc.message)
                return
            files = list(selected) if multiple else [selected]
            paths = [f.get_path() for f in files]
            if not all(paths):
                self.error('Выберите файл на доступном диске.')
                return
            # A suffix added after the native overwrite dialog would bypass its confirmation.
            if save_as is not None and not Path(paths[0]).suffix:
                target = Path(paths[0]).with_suffix('.'+types[0])
                if target.exists():
                    self.ask('Заменить файл?',target.name,[('cancel','Отмена'),('replace','Заменить')],'cancel',
                             lambda key: done(str(target)) if key == 'replace' else None)
                    return
                paths[0] = str(target)
            done(paths if multiple else paths[0])
        start(self,None,chosen)

    def catalog(self):
        launcher = Gtk.UriLauncher(uri=PAGE)
        def opened(source,result):
            try:
                source.launch_finish(result)
            except GLib.Error as exc:
                self.error(exc.message)
        launcher.launch(self,None,opened)

    def snapshot(self):
        p = copy.copy(self.p)
        p.bank = dict(p.bank)
        p.clips = [replace(c) for c in p.clips]
        p.marks = dict(p.marks)
        return p, self.selected

    def remember(self):
        self.undo_stack.append(self.snapshot())
        if len(self.undo_stack) > 40:
            self.undo_stack.pop(0)
        self.redo_stack.clear()
        self.dirty = True

    def history(self, source, dest):
        if source:
            self.player.stop()
            dest.append(self.snapshot())
            self.p, self.selected = source.pop()
            self.frame = min(self.frame, self.p.length)
            self.dirty = True
            self.refresh()

    def undo(self):
        self.history(self.undo_stack, self.redo_stack)

    def redo(self):
        self.history(self.redo_stack, self.undo_stack)

    def current_clip(self):
        return next((c for c in self.p.clips if c.id == self.selected), None)

    def sample_key(self):
        row = self.samples.get_selected_row()
        return row.key if row and row.get_visible() else None

    def bank_controls(self):
        enabled = bool(self.sample_key())
        self.listen_btn.set_sensitive(enabled)
        self.add_btn.set_sensitive(enabled)

    def populate(self, chosen=None):
        signature = tuple((k,id(a)) for k,a in self.p.bank.items())
        if self.bank_signature != signature:
            chosen = chosen or self.sample_key()
            self.samples.remove_all()
            self.bank_signature = signature
            for key, asset in self.p.bank.items():
                group = 'Оригинал' if key in SOUNDS else ('Синтез · старое демо' if key in LEGACY_DEMO else 'Сэмпл')
                content = box(True,2,6)
                content.append(label(asset.name))
                content.append(label(f'{group} · {asset.seconds:.2f} с','caption'))
                row = Gtk.ListBoxRow(child=content, tooltip_text=asset.name)
                row.key = key
                drag = Gtk.DragSource(actions=Gdk.DragAction.COPY)
                drag.connect('prepare',lambda _src,x,y,k=key: Gdk.ContentProvider.new_for_value(k))
                row.add_controller(drag)
                self.samples.append(row)
        if chosen:
            for row in self.samples:
                if row.key == chosen:
                    self.samples.select_row(row)
                    break
        self.filter_items()

    def filter_items(self):
        needle = self.filter.get_text().strip().casefold()
        for row in self.samples:
            if row.key in self.p.bank:
                row.set_visible(needle in self.p.bank[row.key].name.casefold())
        if not self.sample_key():
            self.samples.select_row(next((r for r in self.samples if r.get_visible()),None))
        self.bank_controls()

    def refresh(self):
        self.refreshing = True
        self.set_title(('• ' if self.dirty else '') + self.p.title + ' — Gachi Studio')
        self.heading.set_title(self.p.title)
        self.heading.set_subtitle('Gachi Studio' + (' · есть изменения' if self.dirty else ''))
        self.bpm.set_value(self.p.bpm)
        self.music.set_value(self.p.music_db)
        self.music.set_sensitive(bool(self.p.song))
        self.refreshing = False
        self.populate()
        self.inspector()
        self.timeline.arrange()
        self.display_time()
        self.lookup_action('undo').set_enabled(bool(self.undo_stack))
        self.lookup_action('redo').set_enabled(bool(self.redo_stack))

    def inspector(self):
        c = self.current_clip()
        self.refreshing = True
        self.clip_title.set_text(self.p.bank[c.asset].name if c else 'Выберите фразу на таймлайне')
        self.dup_btn.set_sensitive(bool(c))
        self.del_btn.set_sensitive(bool(c))
        for key,w in self.fields.items():
            w.set_sensitive(bool(c))
            if c:
                w.set_value(getattr(c,key))
            else:
                w.set_text('')
        self.refreshing = False

    def update_modes(self):
        ready = bool(self.p.song and self.frame < len(self.p.song.data))
        mode = self.p.instrumental_at(self.frame)
        self.orig.set_active(ready and not mode)
        self.inst.set_active(ready and mode)
        self.orig.set_sensitive(ready)
        self.inst.set_sensitive(ready)
        self.stem_menu.set_sensitive(bool(self.p.song))
        self.stem_menu.set_tooltip_text(self.p.stem_kind or 'Создать минус или выбрать аудиофайл')

    def display_time(self):
        self.clock.set_text(stamp(self.frame/RATE))
        self.clock.set_tooltip_text('Длина проекта  ' + stamp(self.p.length/RATE))
        self.timeline.queue_draw()
        self.update_modes()

    def select(self, cid):
        self.selected = cid
        self.inspector()
        self.timeline.queue_draw()

    def on_tick(self, frame):
        if not self.previewing:
            self.frame = frame
            self.display_time()
            if self.player.running:
                self.timeline.follow()

    def on_stop(self):
        self.previewing = False
        self.play_btn.set_icon_name('media-playback-start-symbolic')
        self.listen_btn.set_icon_name('media-playback-start-symbolic')

    def start_playback(self):
        if not self.p.length:
            self.note('Сначала добавьте трек или фразу.')
            return
        if self.frame >= self.p.length:
            self.frame = 0
        try:
            self.play_btn.set_icon_name('media-playback-pause-symbolic')
            self.player.play(self.frame, self.p.length, self.p.mix)
        except Exception as exc:
            self.on_stop()
            self.error(exc)

    def toggle(self):
        if self.player.running:
            preview = self.previewing
            self.player.stop()
            if not preview:
                return
        self.start_playback()

    def seek(self, time):
        resume = self.player.running and not self.previewing
        self.player.stop()
        self.frame = max(0, min(self.p.length, frames(time)))
        self.display_time()
        if resume and self.frame < self.p.length:
            self.start_playback()

    def listen_sample(self):
        was_preview = self.previewing
        self.player.stop()
        key = self.sample_key()
        if not key or was_preview:
            return
        data = self.p.bank[key].data
        self.previewing = True
        try:
            self.listen_btn.set_icon_name('media-playback-stop-symbolic')
            self.player.play(0, len(data), lambda pos, size: data[pos:pos+size] * .75)
        except Exception as exc:
            self.on_stop()
            self.error(exc)

    def insert_current(self):
        if key := self.sample_key():
            self.insert(key, self.timeline.quantize(self.frame / RATE))

    def insert(self, key, time):
        self.remember()
        c = self.p.add_clip(key, time)
        self.selected = c.id
        self.refresh()
        self.note(f'Добавлена фраза «{self.p.bank[key].name}» · {stamp(time)}')
        if self.player.running and not self.previewing:
            self.player.end = self.p.length

    def apply_field(self, key):
        c = self.current_clip()
        if not self.refreshing and not self.in_job and c and round(getattr(c, key), self.fields[key].get_digits()) != self.fields[key].get_value():
            self.edit_clip(c.id, key, self.fields[key].get_value())

    def edit_clip(self, cid, key, value):
        c = next((item for item in self.p.clips if item.id == cid), None)
        if not c:
            return
        candidate = replace(c)
        source_length = self.p.bank[c.asset].seconds
        if key in ('trim_in', 'trim_out'):
            if key == 'trim_in':
                value = max(0, min(value, c.trim_out - 1/RATE))
            else:
                value = min(source_length, max(c.trim_in + 1/RATE, value))
            setattr(candidate, key, value)
            if frames(candidate.trim_out) <= frames(candidate.trim_in):
                self.inspector()
                return
            ratio = c.duration / (c.trim_out - c.trim_in)
            candidate.duration = max(.001, (candidate.trim_out-candidate.trim_in)*ratio)
        elif key == 'duration':
            value = max(.001, min(3600., value))
            candidate.duration = value
        else:
            setattr(candidate, key, value)
        if candidate == c:
            self.inspector()
            return
        def commit(_):
            self.remember()
            self.p.clips[self.p.clips.index(c)] = candidate
            if self.player.running and not self.previewing:
                self.player.end = self.p.length
            self.frame = min(self.frame,self.p.length)
            self.refresh()
        if key in ('duration', 'pitch', 'trim_in', 'trim_out'):
            self.inspector()
            self.work('Обработка фразы…',lambda _: self.p.render_clip(candidate),commit)
        else:
            commit(None)

    def duplicate(self):
        if c := self.current_clip():
            self.remember()
            new = replace(c, id=uid(), start=c.start+c.duration)
            self.p.clips.append(new)
            self.selected = new.id
            if self.player.running and not self.previewing:
                self.player.end = self.p.length
            self.refresh()

    def delete(self):
        if c := self.current_clip():
            self.player.stop()
            self.remember()
            self.p.clips.remove(c)
            self.selected = None
            self.frame = min(self.frame, self.p.length)
            self.refresh()

    def update_song_value(self, key, field):
        if not self.refreshing and field.get_value() != getattr(self.p,key):
            self.remember()
            setattr(self.p,key,field.get_value())
            self.refresh()

    def set_mode(self, mode):
        if not self.p.song:
            return
        if mode and not self.p.stem:
            self.update_modes()
            self.stem_menu.popup()
            return
        if self.frame < len(self.p.song.data) and self.p.instrumental_at(self.frame) != mode:
            self.remember()
            self.p.set_mark(self.frame, mode)
            self.note(f'С {stamp(self.frame/RATE)} играет ' + ('минус.' if mode else 'оригинал.'))
        self.refresh()

    def remove_marker(self, frame):
        if frame in self.p.marks and frame:
            self.remember()
            previous = self.p.instrumental_at(frame-1)
            self.p.set_mark(frame, previous)
            self.refresh()

    def attach(self, asset, kind):
        self.remember()
        self.p.stem, self.p.stem_kind = asset, kind
        if self.frame < len(self.p.song.data):
            self.p.set_mark(self.frame, True)
        self.refresh()
        self.note(f'{kind} · переключение между версиями доступно на таймлайне.')

    def prepare(self, method):
        if not self.p.song:
            return
        if method == 'fast':
            self.work('Ослабление голоса в стереозаписи…',lambda report: fast_stem(self.p.song,report),
                      lambda asset: self.attach(asset,'Стереофильтр'))
        else:
            self.ask('Выделить минус нейросетью?',
                     'MDX-Net обработает трек на процессоре. При первом запуске будут скачаны модель (67 МБ) и при необходимости ONNX Runtime.',
                     [('cancel','Отмена'),('start','Начать')],'start',self.start_neural)

    def start_neural(self, response):
        if response == 'start':
            self.work('Подготовка MDX-Net и разделение трека…',lambda report: neural_stem(self.p.song,report),
                      lambda asset: self.attach(asset,'MDX-Net'))

    def import_stem(self):
        if self.p.song:
            self.choose('Минус той же песни',MEDIA,lambda path:
                        self.work('Загрузка минуса…',lambda _: Asset.load(path),self.check_stem))

    def check_stem(self, asset):
        delta = asset.seconds - self.p.song.seconds
        if abs(delta) > .3:
            self.ask('Длительность отличается',f'Разница с оригиналом {delta:+.2f} с. Совместить начала дорожек?',
                     [('cancel','Отмена'),('use','Использовать')],'cancel',
                     lambda key: self.attach(asset,'Готовый минус') if key == 'use' else None)
        else:
            self.attach(asset,'Готовый минус')

    def import_samples(self):
        self.choose('Добавить фразы',MEDIA,self.read_samples,multiple=True)

    def read_samples(self, paths):
        def read(progress):
            assets, errors = {}, []
            for n,path in enumerate(paths):
                try:
                    assets[uid()] = Asset.load(path)
                except Exception as exc:
                    errors.append(f'{Path(path).name}: {exc}')
                progress(round(100*(n+1)/len(paths)))
            return assets,errors
        def add(result):
            assets,errors = result
            if assets:
                self.add_assets(assets)
                self.note(f'Добавлено фраз: {len(assets)}')
            if errors:
                self.error('\n'.join(errors))
        self.work('Импорт фраз…',read,add)

    def add_assets(self, assets):
        self.remember()
        self.p.bank.update(assets)
        self.filter.set_text('')
        self.refresh()
        self.populate(next(iter(assets)))

    def add_pack(self):
        missing = SOUNDS.keys()-self.p.bank.keys()
        if missing:
            self.work('Открытие оригинальных записей…',
                      lambda _: {k:a for k,a in stock().items() if k in missing}, self.add_assets)
        else:
            self.filter.set_text('')
            self.populate(next(iter(SOUNDS)))
            self.note('Все шесть оригинальных записей уже в библиотеке.')

    def open_song(self):
        self.choose('Открыть музыку',MEDIA,lambda path:
                    self.work('Чтение аудиодорожки…',lambda _: Asset.load(path),self.set_song))

    def set_song(self, asset):
        clear_demo = self.demo_open and not self.dirty
        self.remember()
        if clear_demo:
            self.p.clips.clear()
            self.selected = None
        self.demo_open = False
        self.p.title = asset.name
        self.p.song, self.p.stem, self.p.stem_kind = asset, None, ''
        self.p.marks = {0:False}
        self.frame = 0
        self.refresh()
        self.timeline.fit()
        self.note('Откройте «Минус» для удаления вокала. Двойной клик по фразе вставляет её в позицию курсора.')

    def after_save_or_discard(self, fn):
        if not self.dirty:
            fn()
            return
        def decide(response):
            if response == 'save':
                self.save_project(after=fn)
            elif response == 'discard':
                fn()
        self.ask('Сохранить изменения?',self.p.title,
                 [('cancel','Отмена'),('discard','Не сохранять'),('save','Сохранить')],'save',decide)

    def replace_project(self, p, path=None, is_demo=False):
        self.player.stop()
        self.p, self.path, self.demo_open = p, path, is_demo
        self.frame, self.dirty = 0, False
        self.selected = p.clips[0].id if p.clips else None
        self.undo_stack.clear()
        self.redo_stack.clear()
        self.filter.set_text('')
        self.refresh()
        self.timeline.fit()

    def new_project(self):
        def create():
            p = Project()
            p.bank = dict(self.p.bank)
            self.replace_project(p)
            self.note('Откройте трек или добавьте фразы из библиотеки.')
        self.after_save_or_discard(create)

    def load_demo(self):
        def opened(p):
            p.bank.update({k:v for k,v in self.p.bank.items() if k not in p.bank and k not in LEGACY_DEMO})
            self.replace_project(p,is_demo=True)
            self.note('Демопроект с оригинальными записями.')
        self.after_save_or_discard(lambda: self.work('Открытие демопроекта…',lambda _: demo(),opened))

    def open_project(self):
        self.choose('Открыть проект',('gachi',),lambda path: self.after_save_or_discard(lambda: self.open_path(path)))

    def open_path(self, path):
        def opened(p):
            self.replace_project(p,path)
            self.note('Проект открыт · ' + Path(path).name)
        self.work('Чтение проекта…',lambda _: Project.load(path),opened)

    def save_project(self, save_as=False, after=None):
        def write(path):
            def saved(_):
                self.path, self.dirty, self.demo_open = path, False, False
                self.refresh()
                self.note('Проект сохранён · ' + str(path))
                if after:
                    after()
            self.work('Сохранение проекта со всеми дорожками…',lambda _: self.p.save(path),saved)
        if self.path and not save_as:
            write(self.path)
        else:
            self.choose('Сохранить проект',('gachi',),write,save_as=self.path or (self.p.title+'.gachi'))

    def export(self):
        if not self.p.length:
            self.note('Для экспорта добавьте музыку или фразу.')
            return
        def write(path):
            self.work('Сведение в WAV · 44,1 кГц, стерео…',lambda report: self.p.export(path,report),
                      lambda _: self.note('Ремикс экспортирован · '+str(path)))
        self.choose('Экспорт ремикса',('wav',),write,save_as=self.p.title+' — remix.wav')

    def close_request(self, window):
        if self.in_job:
            return True
        if self.dirty and not self.closing:
            def leave():
                self.closing = True
                self.close()
            self.after_save_or_discard(leave)
            return True
        self.player.close()
        return False


class StudioApp(Adw.Application):
    def __init__(self, path=None):
        super().__init__(application_id='local.gachistudio.Editor', flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.path = path

    def do_activate(self):
        window = self.get_active_window()
        if window is None:
            window = Studio(self)
        window.present()
        if self.path:
            window.open_path(self.path)
            self.path = None


if __name__ == '__main__':
    GLib.set_application_name('Gachi Studio')
    sys.exit(StudioApp(sys.argv[1] if len(sys.argv)>1 else None).run(sys.argv[:1]))
