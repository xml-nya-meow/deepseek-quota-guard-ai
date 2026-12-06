"""Clickable isometric views of the seven workspaces, rendered from local UI facts."""
from functools import lru_cache
from math import cos, pi, sin
import tkinter as tk
from tkinter import font as tkfont


# A station's horizontal slot and depth are independent of record order.
# The two branches in roster and cost views represent filters, not sequential actions.
ROUTES = {
    'people': (
        ('名册', 'people.list', 'roster', .17, .05),
        ('已绑定', 'people.bound', 'link', .51, -.26),
        ('待绑定', 'people.unbound', 'split', .83, .18)),
    'fees': (
        ('费用覆盖', 'fees.all', 'ledger', .16, .17),
        ('待补费用', 'fees.incomplete', 'partial', .49, -.14),
        ('已达线', 'fees.triggered', 'threshold', .83, .05)),
    'manage': (
        ('账户核验', 'manage.account', 'shield', .15, .05),
        ('读取账单', 'manage.fees', 'scan', .50, .04),
        ('自动巡检', 'manage.monitor', 'orbit', .84, .04)),
    'recovery': (
        ('原操作', 'recovery.original', 'archive', .16, -.12),
        ('待核实', 'recovery.pending', 'scan', .50, .20),
        ('处理记录', 'recovery.history', 'ledger', .84, -.22)),
    'gateway': (
        ('虚拟客户端', 'gateway.client', 'terminal', .16, .16),
        ('团队网关', 'gateway.connection', 'hub', .50, -.25),
        ('上游服务', 'gateway.upstream', 'server', .84, .16)),
    'activity': (
        ('账本事件', 'activity.all', 'archive', .15, .25),
        ('费用记录', 'activity.fees', 'ledger', .50, 0),
        ('待核实记录', 'activity.pending', 'partial', .85, -.23)),
    'settings': (
        ('本机数据', 'settings.data', 'server', .18, .12),
        ('表格预设', 'settings.defaults', 'sliders', .49, -.22),
        ('巡检间隔', 'settings.interval', 'clock', .82, .10)),
}

BG, FLOOR, LINE, GHOST = '#091723', '#102739', '#224153', '#52728a'
WHITE, MUTED, AQUA, PURPLE, CORAL = '#edf9ff', '#a0b9c9', '#75e8d9', '#b7a6ff', '#ffab99'

# The scene material identifies the workspace. Status colors still come exclusively
# from station_status, including when a count or connection has not been checked.
SCENES = {
    'people':   ('#37646d', '#655184', ('island', 'rings', 'rings')),
    'fees':     ('#365e70', '#756080', ('shelf', 'shelf', 'sill')),
    'manage':   ('#355e68', '#545686', ('sill', 'rings', 'island')),
    'recovery': ('#545481', '#4e6577', ('shelf', 'rings', 'sill')),
    'gateway':  ('#56547b', '#386879', ('sill', 'hub', 'shelf')),
    'activity': ('#466a77', '#665478', ('sill', 'shelf', 'island')),
    'settings': ('#425e73', '#625b83', ('hub', 'sill', 'rings')),
}


@lru_cache(maxsize=256)
def _mix(left, right, weight):
    return '#' + ''.join(f'{round(int(left[i:i+2],16)*(1-weight)+int(right[i:i+2],16)*weight):02x}'
                         for i in (1,3,5))

# Only these physical stacks encode quantities. Other objects are navigation symbols.
LAYERS = {'fees': ('complete', None, None), 'activity': ('events', 'fee_events', None),
          'recovery': (None, None, 'events'), 'people': ('managed', None, None)}


def station_status(route, facts):
    def count(key, unit, *, warning=False):
        value = facts.get(key)
        if type(value) is not int or value < 0:
            return '待核对', MUTED
        return f'{value} {unit}', (CORAL if warning else AQUA) if value else MUTED

    def gap(total_key, sub_key, unit):
        total, sub = facts.get(total_key), facts.get(sub_key)
        if type(total) is not int or type(sub) is not int or not 0 <= sub <= total:
            return '待核对', MUTED
        return f'{total-sub} {unit}', PURPLE if total > sub else MUTED

    def known(flag, yes, no, unknown='待核验'):
        value = facts.get(flag)
        if value is True:
            return yes, AQUA
        if value is False:
            return no, MUTED
        return unknown, MUTED

    if route == 'people':
        return count('managed', '人'), count('bound', '人'), gap('managed', 'bound', '人')
    if route == 'fees':
        return count('complete', '人'), gap('managed', 'complete', '人'), count('candidates', '人', warning=True)
    if route == 'manage':
        monitor = ('运行中', AQUA) if facts.get('automatic') else known('observing', '只读巡检', '未开启')
        return known('session_ready', '已核验', '待核验'), count('complete', '人'), monitor
    if route == 'recovery':
        return ('操作依据', PURPLE), count('pending', '条', warning=True), count('events', '条')
    if route == 'gateway':
        return ('接入配置', PURPLE), known('gateway_online', '端口在线', '连接失败', '待检查'), ('未核验', MUTED)
    if route == 'activity':
        financial = count('fee_events', '条') if facts.get('fee_events') is not None else ('查看记录', MUTED)
        return count('events', '条'), financial, count('pending', '条', warning=True)
    seconds = facts.get('interval')
    interval = (f'{seconds} 秒', AQUA) if type(seconds) is int and seconds > 0 else ('待设置', MUTED)
    return known('ledger_ready', '账本已打开', '待打开', '查看目录'), ('查看预设', PURPLE), interval


class _Model:
    """Project station geometry onto a common isometric ground plane."""
    def __init__(self, canvas, x, y, scale, accent, tag, count=None, material=FLOOR):
        self.canvas, self.x, self.y, self.s = canvas, x, y, scale
        self.ink, self.tag = accent, tag
        self.count = count
        self.material = material

    def project(self, xyz):
        x, y, z = xyz
        return self.x + (x-y)*self.s, self.y + ((x+y)*.36 - z)*self.s

    def path(self, points, color=None, *, fill=None, width=1, dash=None):
        coords = [v for p in points for v in self.project(p)]
        if fill:
            self.canvas.create_polygon(coords, fill=fill, outline=color or LINE, width=width, tags=self.tag)
        else:
            self.canvas.create_line(coords, fill=color or self.ink, width=width, dash=dash, tags=self.tag)

    def dot(self, xyz, radius=2, color=None):
        x, y = self.project(xyz)
        color = color or self.ink
        if radius >= 2.5 and color != MUTED:
            self.canvas.create_oval(x-radius-2,y-radius-2,x+radius+2,y+radius+2,
                                    fill='#315163', outline='', tags=self.tag)
        self.canvas.create_oval(x-radius, y-radius, x+radius, y+radius, fill=color, outline='', tags=self.tag)

    def ring(self, x, y, z, radius, *, color=None, n=24, fill=None):
        points = [(x+radius*cos(i*2*pi/n), y+radius*sin(i*2*pi/n), z) for i in range(n+1)]
        self.path(points, color, fill=fill)

    def box(self, x, y, z, dx, dy, dz):
        a,b,c,d = (x,y,z+dz),(x+dx,y,z+dz),(x+dx,y+dy,z+dz),(x,y+dy,z+dz)
        self.path([b,(b[0],b[1],z),(c[0],c[1],z),c], '#43647d', fill='#233d54')
        self.path([d,(d[0],d[1],z),(c[0],c[1],z),c], _mix(self.material, MUTED,.40),
                  fill=_mix('#152d41', self.material,.28))
        self.path([a,b,c,d], self.ink, fill=_mix(self.material, self.ink,.14))

    def mount(self, profile, hover):
        """A station's screen-space footprint. Two bevels follow its actual front edge."""
        size, x, y = self.s, self.x, self.y
        if profile in ('rings','island'):
            # The ellipse starts at the left rim and visits the visible front first.
            half = 9
            width,depth = (1.20,.36) if profile=='rings' else (1.25,.33)
            front = [(-width*cos(i*pi/half), depth*sin(i*pi/half)) for i in range(half+1)]
            back = [(width*cos(i*pi/half), -depth*sin(i*pi/half)) for i in range(1,half)]
        elif profile=='shelf':
            front = [(-1.29,.02),(-1.18,.09),(.15,.38),(1.20,.02)]
            back = [(1.30,-.07),(-.10,-.36)]
        elif profile=='sill':
            front = [(-1.30,-.06),(-.97,.15),(-.35,.34),(.81,.13),(1.20,-.08)]
            back = [(.54,-.32),(-.71,-.22)]
        else:
            front = [(-1.21,-.02),(-.92,.18),(-.15,.35),(.78,.24),(1.21,-.02)]
            back = [(.90,-.22),(.07,-.35),(-.86,-.21)]

        def outline(points, *, drop=0, inset=1):
            return [(x+px*size*inset, y+(py*inset+drop)*size) for px,py in points]

        shape = front+back
        thickness = .09 if profile in ('rings','sill') else .135
        material = self.material
        c = self.canvas
        c.create_polygon(outline(shape,drop=thickness+.05), fill='#091624', outline='', tags=self.tag)
        middle = len(front)//2
        for section, shade in ((front[:middle+1],.73),(front[middle:],.46)):
            face=outline(section)+outline(section[::-1],drop=thickness)
            c.create_polygon(face, fill=_mix('#142536',material,shade), outline='', tags=(self.tag,'mount_bevel'))
        c.create_polygon(outline(shape),fill=_mix('#132839',material,.65),
                         outline=self.ink if hover else _mix(material,'#adbdca',.42),
                         tags=(self.tag,'mount_'+profile))
        if profile in ('rings','hub','island'):
            c.create_line(outline(shape+[shape[0]],inset=.77),fill=_mix(material,'#9abcca',.24),tags=self.tag)
        else:
            c.create_line(outline(front,inset=.84),fill=_mix(material,'#a6c0ce',.34),tags=self.tag)
        c.create_line(outline(front[:middle+1],drop=thickness*.65),fill=_mix(material,'#acb9c8',.26),tags=self.tag)

    def ledger(self):
        # An empty shelf must not acquire imaginary billing records.
        layers = 1 if self.count is None else min(self.count, 5)
        self.box(-.72,-.41,-.06,1.44,.88,.08)
        for index in range(layers):
            z = .05+index*.115
            self.box(-.66,-.38,z,1.30,.78,.095)
        if layers:
            z=.05+(layers-1)*.115+.105
            for y in (-.19, .0, .19):
                self.path([(-.41,y,z),(.28,y,z)],self.ink,width=2)
            self.path([(-.46,-.31,z),(-.46,.32,z)],PURPLE)

    def archive(self):
        for z in (.02,.34):
            self.box(-.47,-.41,z,.94,.82,.28)
            self.path([(-.12,.42,z+.18),(.17,.42,z+.18)], self.ink, width=2)

    def partial(self):
        self.path([(-.58,-.42,.04),(.55,-.42,.04),(.55,.42,.04),(-.58,.42,.04),(-.58,-.42,.04)], GHOST)
        self.path([(-.53,-.38,.36),(.53,-.38,.36),(.53,-.04,.36),(.10,.40,.36),(-.53,.40,.36)],
                  self.ink, fill='#1b3349')
        self.path([(.53,-.04,.36),(.53,.40,.36),(.10,.40,.36)], GHOST, dash=(2,2))
        self.dot((.53,.40,.36),color=self.ink)

    def threshold(self):
        self.box(-.66,-.38,0,1.35,.75,.12)
        self.path([(-.03,-.48,.10),(-.03,-.48,.90),(-.03,.48,.90),(-.03,.48,.10)],
                  self.ink, fill='#314356')
        for z in (.31,.55,.78):
            self.path([(-.03,-.48,z),(-.03,.48,z)],GHOST,dash=(2,3))
        self.path([(-.60,.04,.20),(.48,.04,.62)], self.ink, width=3)
        self.dot((.48,.04,.62),4)

    def server(self):
        for z in (0,.25,.50):
            self.box(-.46,-.32,z,.92,.64,.19)
            for x in (-.27,-.13):
                self.dot((x,.325,z+.105),1.3)

    def hub(self):
        self.ring(0,0,.02,.79,color=GHOST,n=6)
        self.ring(0,0,.25,.79,n=6,fill='#35546c')
        self.ring(0,0,.33,.66,n=6,fill='#19374e')
        for a in range(6):
            x,y=.66*cos(a*pi/3),.66*sin(a*pi/3)
            self.path([(x,y,.02),(x,y,.33)],GHOST)
            self.path([(x,y,.33),(0,0,.80)],self.ink)
        self.ring(0,0,.53,.37,n=6)
        self.dot((0,0,.80),3)

    def terminal(self):
        self.box(-.52,-.24,0,1.04,.55,.08)
        front = [(-.55,-.16,.14),(.55,-.16,.14),(.55,-.16,.87),(-.55,-.16,.87)]
        self.path(front,self.ink,fill='#182f42')
        self.path([(-.34,-.15,.65),(-.20,-.15,.54),(-.34,-.15,.46)],AQUA)
        self.path([(-.10,-.15,.43),(.12,-.15,.43)],AQUA)

    def roster(self):
        cluster = [(-.40,-.23,.70), (.38,-.20,.70), (0,.25,.98)]
        visible = len(cluster) if self.count is None else min(self.count, len(cluster))
        for x,y,size in cluster[len(cluster)-visible:]:
            self.box(x-.21*size,y-.14*size,.02,.42*size,.28*size,.33*size)
            mid = .57*size
            a,b,c,d = (x,y,mid+.18*size),(x+.17*size,y,mid),(x,y,mid-.17*size),(x,y+.17*size,mid)
            self.path([a,b,c,d],self.ink,fill='#426278')
            self.path([a,d,c,(x-.16*size,y,mid)],self.ink,fill='#253d52')
            self.dot(a,2)
        if not visible:
            self.ring(0,0,.02,.40,color=GHOST)

    def link(self, broken=False):
        gap=.48 if broken else .22
        for side in (-1,1):
            points=[]
            for a in range(29):
                theta = a*pi/14
                t = .43*cos(theta)
                x,y = (side*gap+t,.16*t) if side < 0 else (side*gap+.45*t,-.62*t)
                points.append((x,y,.45+.34*sin(theta)))
            if broken:
                points=points[3:25]
            self.path([(x,y+.055,z-.035) for x,y,z in points],'#36536e',width=6)
            self.path(points,self.ink,width=3)
            self.path(points[4:10],'#d4e8f4',width=1)

    def shield(self):
        edge=[(-.52,0,.71),(0,0,.96),(.52,0,.71),(.40,0,.29),(0,0,.03),(-.40,0,.29)]
        self.path([(x,y-.16,z) for x,y,z in edge]+[(edge[0][0],-.16,edge[0][2])],GHOST)
        self.path(edge,self.ink,fill='#19384c')
        if self.ink == AQUA:
            self.path([(-.17,.01,.52),(-.03,.01,.37),(.24,.01,.64)],self.ink,width=2)
        else:
            self.path([(-.14,.01,.50),(.14,.01,.50)],GHOST)

    def scan(self):
        self.ring(0,0,.02,.70,color=GHOST,fill='#23394c')
        for x,y in ((-.45,-.16),(.34,-.36),(.23,.45)):
            self.path([(x,y,.03),(x*.76,y*.76,.61)],GHOST)
        self.ring(0,0,.28,.59,color=self.ink)
        self.ring(0,0,.57,.46,color=self.ink)
        self.ring(0,0,.62,.41,color=GHOST)
        self.path([(0,0,.04),(0,0,.85)],self.ink,width=2)
        self.dot((0,0,.85),4)

    def orbit(self):
        self.ring(0,0,.21,.64,color=self.ink)
        self.ring(0,0,.21,.29,color=GHOST,n=6)
        self.path([(-.52,0,.23),(-.25,0,.58),(0,0,.82),(.38,0,.50),(.52,0,.21)],PURPLE)
        self.dot((0,0,.82),3)
        for a in (0,2*pi/3,4*pi/3):
            self.dot((.64*cos(a),.64*sin(a),.21))

    def sliders(self):
        self.box(-.48,-.42,0,.96,.84,.12)
        for x,z in ((-.30,.55),(0,.34),(.30,.72)):
            self.path([(x,0,.13),(x,0,.86)],GHOST)
            self.box(x-.09,-.11,z,.18,.22,.10)

    def clock(self):
        points=[(.50*cos(a*pi/16),0,.48+.47*sin(a*pi/16)) for a in range(33)]
        self.path(points,self.ink,fill='#1a3448')
        for a in range(8):
            self.dot((.41*cos(a*pi/4),0,.48+.37*sin(a*pi/4)),1)
        self.path([(0,0,.78),(0,0,.48),(.24,0,.53)],self.ink,width=2)
        self.dot((0,0,.48),2)



class WorkspaceScene(tk.Canvas):
    """Navigate existing page controls. The model never issues a platform request."""
    def __init__(self, parent, route, on_action):
        if route not in ROUTES:
            raise ValueError(f"Unknown workspace: {route}")
        super().__init__(parent, width=1, height='89p', bg=BG, borderwidth=0,
                         highlightthickness=1, highlightbackground=LINE, highlightcolor=PURPLE,
                         takefocus=True)
        self.route = route
        self._action = on_action
        self._status = station_status(route, {})
        self._counts = (None, None, None)
        self._hover = self._focus = None
        self._boxes = []
        self._title = tkfont.Font(self, family='Microsoft YaHei UI', size=10, weight='bold')
        self._number = tkfont.Font(self, family='Microsoft YaHei UI', size=13, weight='bold')
        self._compact_value = tkfont.Font(self, family='Microsoft YaHei UI', size=10, weight='bold')
        self.bind('<Configure>', self._draw)
        self.bind('<Motion>', self._motion)
        self.bind('<Leave>', self._leave)
        self.bind('<Button-1>', self._click)
        self.bind('<FocusIn>', self._focus_in)
        self.bind('<FocusOut>', self._draw)
        self.bind('<Left>', lambda _: self._step(-1))
        self.bind('<Right>', lambda _: self._step(1))
        self.bind('<Home>', lambda _: self._focus_at(0))
        self.bind('<End>', lambda _: self._focus_at(2))
        self.bind('<Return>', self._activate)
        self.bind('<space>', self._activate)

    def show(self, facts):
        status = station_status(self.route, facts)
        counts = tuple(facts.get(key) if key and type(facts.get(key)) is int and facts[key] >= 0 else None
                       for key in LAYERS.get(self.route, (None, None, None)))
        if (status, counts) != (self._status, self._counts):
            self._status = status
            self._counts = counts
            self._draw()

    def _hit(self, event):
        for i,(left,top,right,bottom) in enumerate(self._boxes):
            if left <= event.x <= right and top <= event.y <= bottom:
                return i
        return None

    def _motion(self, event):
        hit = self._hit(event)
        if hit != self._hover:
            self._hover = hit
            self.configure(cursor='hand2' if hit is not None else '')
            self._draw()

    def _leave(self, _event):
        if self._hover is not None:
            self._hover = None
            self.configure(cursor='')
            self._draw()

    def _click(self, event):
        hit = self._hit(event)
        if hit is not None:
            self._focus = hit
            self.focus_set()
            self._activate()

    def _focus_in(self, _event):
        self._focus_at(self._focus if self._focus is not None else 0)

    def _focus_at(self, index):
        self._focus = index
        self._draw()
        return 'break'

    def _step(self, delta):
        return self._focus_at(((self._focus or 0) + delta) % 3)

    def _activate(self, _event=None):
        if self._focus is not None:
            self._action(ROUTES[self.route][self._focus][1])
        return 'break'

    def _draw(self, _event=None):
        w,h = self.winfo_width(),self.winfo_height()
        self.delete('all')
        self._boxes = []
        if w <= 5 or h <= 5:
            return
        material_a, material_b, mounts = SCENES[self.route]
        mid = h*.33
        # Sky, back wall and near floor are lit by the same two station materials.
        # Broad diagonal faces survive at small sizes without a decorative bitmap.
        self.create_rectangle(0,0,w,h,fill=_mix(BG,material_a,.12),outline='')
        self.create_polygon(0,0,w*.44,0,w*.27,mid,0,h*.49,fill=_mix(BG,material_a,.19),outline='')
        self.create_polygon(w*.7,0,w,0,w,mid,w*.46,mid,fill=_mix(BG,material_b,.13),outline='')
        self.create_rectangle(0,mid,w,h,fill=_mix(FLOOR,material_a,.21),outline='')
        self.create_polygon(w*.5,mid,w,mid,w,h,w*.28,h,fill=_mix(FLOOR,material_b,.24),outline='')
        for dx in range(-int(h), w+int(h), max(24,round(h*.48))):
            self.create_line(dx,mid,dx+h*.67,h,fill=_mix(FLOOR,material_a,.42))
        for frac in (.33,.45,.65,.91):
            self.create_line(0,h*frac,w,h*frac,fill=_mix(FLOOR,material_b,.37))
        titles = ROUTES[self.route]
        wide = w >= self.winfo_pixels('525p')
        s = min(h*(.52 if wide else .40),w*.075)
        sizes = (s*1.07, s*.94, s) if self.route in ('fees','people','activity','settings') else (s*.94,s*1.10,s*.95)
        value_font = self._number if wide else self._compact_value
        stations = []
        for i,(title,_action,_model,x,depth) in enumerate(titles):
            base_y = h*((.68 if wide else .46) + depth*.21)
            model_x = w*x
            if wide:
                label_width = max(self._title.measure(title),value_font.measure(self._status[i][0]))
                model_x = min(model_x-s*.68, w-label_width-12-sizes[i]*1.47)
            stations.append((model_x,base_y))

        # All connectors are topology, not a live traffic/transfer indicator.
        edges = ((0,1),(0,2)) if self.route in ('people','fees') else ((0,1),(1,2))
        for index,(src,dest) in enumerate(edges):
            x1,y1 = stations[src]
            x2,y2 = stations[dest]
            reach = x2-x1
            branch = self.route in ('people', 'fees') and index
            lane = h*(.86 if wide else .51) if branch else (y1+y2)*.5 - s*(.20 if index else .34)
            bend = lane - s*(.24 if index else -.21)
            route = [(x1,y1),(x1+reach*.17,lane),(x1+reach*.46,lane),
                     (x1+reach*.54,bend),(x2-reach*.16,bend),(x2,y2)]
            shadow = [(x+3,y+7) for x,y in route]
            self.create_line(shadow,fill='#071521',width=7)
            self.create_line(route,fill='#0c1c2c',width=9)
            self.create_line(route,fill='#665986' if index else '#336678',width=5,tags='topology')
            self.create_line([(x,y-2) for x,y in route],fill='#ae9dd5' if index else '#88bec5',width=1)
            # Elevation supports and socket joints make the branch crossing legible.
            for x,y in (route[2],route[3]):
                self.create_line(x,y+3,x+2,y+8,fill='#527389',width=2)
                self.create_oval(x-2,y-2,x+2,y+2,fill=PURPLE if index else '#97c7cf',outline='')
            if self.route in ('manage','gateway','activity'):
                x,y = route[1]
                for shift in (7,14):
                    self.create_line(x+shift-2,y-5,x+shift+2,y-2,x+shift-2,y+1,fill='#a1c1cd',width=2)
        has_focus = str(self.tk.call('focus')) == str(self)
        for i,((title,_,shape,_,_), (x,y), (value,color)) in enumerate(zip(titles,stations,self._status)):
            # Resting nodes remain visible in the empty state; only verified facts
            # receive the bright data accent.
            tag = 'station'+str(i)
            size = sizes[i]
            material = _mix(material_a,material_b, (0,.47,1)[i])
            model = _Model(self,x,y,size,color,tag,self._counts[i],material)
            hover = i == self._hover or has_focus and i == self._focus
            model.mount(mounts[i],hover)
            if shape == 'split':
                model.link(broken=True)
            else:
                getattr(model,shape)()
            if wide:
                title_h=self._title.metrics('linespace')
                tx,ty,anchor = x+size*1.47, max(title_h*.70+2, min(h*.25, y-size*.94-8)),'w'
                label_width=max(self._title.measure(title),value_font.measure(value))
                label_end=min(w-3,tx+label_width+6)
                # Open-ended callout anchored to the object. Labels stay above the bus,
                # instead of floating on an opaque rectangular tile.
                ly=ty-title_h*.56
                ax,ay=x+size*.75, y-size*.34
                self.create_line(ax,ay,tx-13,ly+4,tx-7,ly+4,fill=_mix(material,color,.58),tags=tag)
                self.create_oval(ax-1.5,ay-1.5,ax+1.5,ay+1.5,fill=color,outline='',tags=tag)
                box=(max(2,x-size*1.47), max(2,y-size*1.08), label_end, min(h-2,y+size*.70))
            else:
                tx,ty,anchor = x,h*.72,'center'
                half_width=min(w*.157,max(size*1.49,self._title.measure(title)/2+6,value_font.measure(value)/2+6))
                box=(x-half_width,max(2,y-size*1.12),x+half_width,h-2)
            self.create_text(tx,ty,text=title,fill=WHITE if hover else '#d5e9f1',anchor=anchor,
                             font=self._title,tags=(tag,'station_title'))
            self.create_text(tx,ty+self._title.metrics('linespace')+1,text=value,fill=color,anchor=anchor,
                             font=value_font,tags=(tag,'station_status'))
            self._boxes.append(box)
            if i == self._focus and has_focus:
                self.create_rectangle(*box,outline=PURPLE,dash=(3,3))
