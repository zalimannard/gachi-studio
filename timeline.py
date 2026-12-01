"""GTK timeline with a viewport-sized canvas and sample-accurate time coordinates."""
import math

import gi
import numpy as np
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, GObject, Gtk, Pango, PangoCairo

from audio import RATE, frames


def stamp(seconds):
    millis = max(0, round(seconds * 1000))
    return f'{millis//60000:02d}:{millis//1000%60:02d}.{millis%1000:03d}'


def color(cr, hex_value):
    cr.set_source_rgb(*(int(hex_value[i:i+2], 16)/255 for i in (0, 2, 4)))


class Timeline(Gtk.DrawingArea):
    pad = 16
    first_lane = 189
    lane_height = 42

    def __init__(self, studio):
        super().__init__(hexpand=True, vexpand=True, focusable=True)
        self.studio = studio
        self.scale = 55.
        self.snap = 0.
        self.drag = None
        self.rects = {}
        self.adjust = Gtk.Adjustment()
        self.adjust.connect('value-changed', lambda *_: self.queue_draw())
        self.set_draw_func(self.draw_timeline)
        self.connect('resize', lambda *_: self.update_scroll())
        self.set_tooltip_text('Клик — перейти. Тяните фразу для перемещения, правый край — для растяжения. Правый клик в строке вокала удаляет метку.')
        self.style = Adw.StyleManager.get_default()
        self.style.connect('notify::dark', lambda *_: self.queue_draw())
        drag = Gtk.GestureDrag(button=1)
        drag.connect('drag-begin', self.begin)
        drag.connect('drag-update', self.move)
        drag.connect('drag-end', self.end)
        self.add_controller(drag)
        context = Gtk.GestureClick(button=3)
        context.connect('pressed', self.right_click)
        self.add_controller(context)
        motion = Gtk.EventControllerMotion()
        motion.connect('motion', self.hover)
        self.add_controller(motion)
        target = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.COPY)
        target.connect('drop', self.drop)
        self.add_controller(target)

    def extent(self):
        return max(8., self.studio.p.length/RATE + 1)

    def update_scroll(self):
        width = max(1, self.get_width())
        total = max(width, self.extent()*self.scale+2*self.pad)
        self.adjust.configure(min(self.adjust.get_value(), total-width), 0, total, 32, width*.85, width)

    def arrange(self):
        self.rects.clear()
        lanes = []
        for clip in sorted(self.studio.p.clips, key=lambda c: c.start):
            x = self.pad + clip.start*self.scale
            width = max(5, clip.duration*self.scale)
            lane = next((i for i, end in enumerate(lanes) if end <= x + .01), len(lanes))
            if lane == len(lanes):
                lanes.append(0)
            lanes[lane] = x + width
            self.rects[clip.id] = (x, self.first_lane+lane*self.lane_height, width, self.lane_height-5)
        self.set_content_height(self.first_lane + max(2, len(lanes))*self.lane_height + 12)
        self.update_scroll()
        self.queue_draw()

    def fit(self):
        if self.get_width() > 2*self.pad:
            self.scale = max(.01, (self.get_width()-2*self.pad)/self.extent())
            self.adjust.set_value(0)
            self.arrange()

    def follow(self):
        x = self.pad + self.studio.frame/RATE*self.scale
        offset = self.adjust.get_value()
        if x < offset or x >= offset+self.get_width():
            self.adjust.set_value(max(0., x-self.pad))

    def zoom(self, factor):
        self.scale = min(1500., max(.01, self.scale*factor))
        self.arrange()
        self.follow()

    def quantize(self, time):
        step = 60/self.studio.p.bpm*self.snap
        return max(0., round(time/step)*step if step else time)

    def time_at(self, x):
        return max(0., (x+self.adjust.get_value()-self.pad)/self.scale)

    def hit(self, x, y):
        world = x+self.adjust.get_value()
        for cid, (left, top, w, h) in reversed(self.rects.items()):
            if left <= world <= left+w and top <= y <= top+h:
                return cid, 'duration' if left+w-world <= min(w/3, 10) else 'start'
        return None, None

    def begin(self, gesture, x, y):
        self.grab_focus()
        cid, mode = self.hit(x, y)
        if cid:
            self.studio.select(cid)
            self.drag = (cid, mode, getattr(self.studio.current_clip(), mode), None)
        else:
            self.studio.seek(self.time_at(x))

    def move(self, gesture, dx, dy):
        if self.drag and abs(dx) >= 3:
            cid, mode, original, _ = self.drag
            value = self.quantize(original+dx/self.scale)
            self.drag = cid, mode, original, max(.025 if mode == 'duration' else 0., value)
            self.queue_draw()

    def end(self, gesture, dx, dy):
        if self.drag:
            self.move(gesture, dx, dy)
            cid, mode, _, value = self.drag
            self.drag = None
            if value is not None:
                self.studio.edit_clip(cid, mode, value)
            self.queue_draw()

    def hover(self, controller, x, y):
        _, mode = self.hit(x, y)
        self.set_cursor_from_name({'start':'grab','duration':'ew-resize'}.get(mode, 'crosshair'))

    def right_click(self, gesture, clicks, x, y):
        p = self.studio.p
        point = frames(self.time_at(x))
        if p.song and point < len(p.song.data) and 137 <= y <= 160:
            self.studio.remove_marker(max(k for k in p.marks if k <= point))

    def drop(self, target, key, x, y):
        if key not in self.studio.p.bank:
            return False
        self.studio.insert(key, self.quantize(self.time_at(x)))
        return True

    def draw_timeline(self, area, cr, width, height):
        p, dark = self.studio.p, self.style.get_dark()
        offset = self.adjust.get_value()
        bg, grid, fg = ('202421','343b35','b5c3b8') if dark else ('f7f9f7','dce3dd','415247')
        music, wave, m_text = ('334834','a3d997','d2efcf') if dark else ('d9ecd5','52904d','254628')
        phrase, peaks, p_text = ('423952','bd9ce9','efe3ff') if dark else ('e9dff5','9167b4','513664')
        color(cr, bg)
        cr.paint()
        layout = PangoCairo.create_layout(cr)
        def text(x, y, value, tint, size=10, bold=False, max_width=None):
            if max_width is not None and max_width <= 3:
                return
            layout.set_font_description(Pango.FontDescription.from_string(('Sans Bold ' if bold else 'Sans ') + str(size)))
            layout.set_width(-1 if max_width is None else int(max_width*Pango.SCALE))
            layout.set_ellipsize(Pango.EllipsizeMode.END)
            layout.set_text(value, -1)
            cr.move_to(x, y)
            color(cr, tint)
            PangoCairo.show_layout(cr, layout)
        def rect(x, y, w, h, fill, border):
            cr.rectangle(x+.5,y+.5,max(.1,w-1),h-1)
            color(cr, fill)
            cr.fill_preserve()
            color(cr,border)
            cr.set_line_width(1)
            cr.stroke()
        def waveform(x, y, w, h, asset, a, b, ink):
            if w < 4 or b <= a:
                return
            left, right = max(0.,x+1), min(float(width), x+w-1)
            xs = np.arange(left, right, 3.)
            indices = np.clip(((a+(xs-x)/w*(b-a))*RATE/256).astype(int), 0, len(asset.peaks)-1)
            step = max(1, math.ceil(3*(b-a)*RATE/(256*w)))
            color(cr, ink)
            cr.set_line_width(1.7)
            for x_bar, i in zip(xs, indices):
                peak = asset.peaks[i:i+step].max()
                amplitude = max(.6, min(1., math.sqrt(peak))*h*.47)
                cr.move_to(x_bar, y+h/2-amplitude)
                cr.line_to(x_bar, y+h/2+amplitude)
            cr.stroke()

        beat = 60/p.bpm
        while beat*self.scale < 17:
            beat *= 2
        while beat*self.scale > 90:
            beat /= 2
        major = 1
        while major*beat*self.scale < 78:
            major *= 2
        for n in range(math.floor(self.time_at(0)/beat), math.ceil(self.time_at(width)/beat)+1):
            t = n*beat
            x = self.pad + t*self.scale - offset
            cr.set_line_width(.9 if n%major == 0 else .5)
            color(cr,grid)
            cr.move_to(x,24)
            cr.line_to(x,height)
            cr.stroke()
            if n%major == 0:
                text(x+3,4,stamp(t)[:5] if abs(t-round(t)) < 1e-5 else stamp(t)[:-1],fg,8)
        text(12,30,'Музыка',fg,9,True)
        text(12,117,'Вокал',fg,9,True)
        text(12,167,'Фразы',fg,9,True)
        if p.song:
            x, w = self.pad-offset, p.song.seconds*self.scale
            rect(x,49,w,58,music,wave)
            tx = max(4.,x+6)
            text(tx,51,p.song.name,m_text,9,True,min(width-tx,x+w-tx-1))
            waveform(x,69,w,35,p.song,0,p.song.seconds,wave)
            marks = sorted(p.marks.items())
            for i,(frame, mode) in enumerate(marks):
                end = marks[i+1][0]/RATE if i+1<len(marks) else p.song.seconds
                left = x + frame/RATE*self.scale
                right = x + end*self.scale
                if right < 0 or left > width:
                    continue
                rect(left,137,right-left,23,phrase if mode else music,peaks if mode else wave)
                tx = max(4.,left+5)
                text(tx,139,'Минус' if mode else 'С голосом',p_text if mode else m_text,9,False,right-tx-2)
        else:
            text(16,65,'Откройте трек',fg)
        for clip in p.clips:
            if clip.id not in self.rects:
                continue
            left,y,w,h = self.rects[clip.id]
            x = left-offset
            if x+w < 0 or x > width:
                continue
            active = self.studio.selected == clip.id
            rect(x,y,w,h,phrase,p_text if active else peaks)
            tx = max(3.,x+5)
            text(tx,y+2,p.bank[clip.asset].name,p_text,9,True,x+w-tx-2)
            waveform(x,y+17,w,h-19,p.bank[clip.asset],clip.trim_in,clip.trim_out,peaks)
            if active and w>10:
                color(cr,p_text)
                cr.rectangle(x+w-4,y+h/2-5,2,10)
                cr.fill()
        if not p.clips:
            text(16,self.first_lane+7,'Перетащите фразу из библиотеки',fg)
        if self.drag and self.drag[3] is not None:
            cid, mode, _, value = self.drag
            x,y,w,h = self.rects[cid]
            if mode == 'start':
                x = self.pad + value*self.scale
            else:
                w = value*self.scale
            color(cr,p_text)
            cr.set_dash([4,3])
            cr.rectangle(x-offset,y,w,h)
            cr.stroke()
            cr.set_dash([])
        x = self.pad+self.studio.frame/RATE*self.scale-offset
        color(cr,'e1a34b' if dark else '995603')
        cr.set_line_width(1.5)
        cr.move_to(x,0)
        cr.line_to(x,height)
        cr.stroke()
        cr.move_to(x-5,0)
        cr.line_to(x+5,0)
        cr.line_to(x+5,8)
        cr.line_to(x,13)
        cr.line_to(x-5,8)
        cr.close_path()
        cr.fill()
