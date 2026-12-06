"""Clickable isometric views of the seven workspaces, rendered from local UI facts."""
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
    def __init__(self, canvas, x, y, scale, accent, tag):
        self.canvas, self.x, self.y, self.s = canvas, x, y, scale
        self.ink, self.tag = accent, tag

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
        self.path([b,(b[0],b[1],z),(c[0],c[1],z),c], LINE, fill='#142c40')
        self.path([d,(d[0],d[1],z),(c[0],c[1],z),c], GHOST, fill='#102435')
        self.path([a,b,c,d], self.ink, fill='#234050')

    def ledger(self):
        for z in (0,.19,.38):
            self.box(-.57,-.38,z,1.14,.76,.105)
        for y in (-.20,.02,.20):
            self.path([(-.31,y,.51),(.25,y,.51)], self.ink)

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
        self.box(-.57,-.32,0,1.16,.64,.08)
        self.path([(-.03,-.44,.06),(-.03,-.44,.88),(-.03,.44,.88),(-.03,.44,.06)],
                  self.ink, fill='#243448')
        self.path([(-.55,0,.16),(.40,0,.60)], self.ink, width=2)
        self.dot((.40,0,.60),3)

    def server(self):
        for z in (0,.25,.50):
            self.box(-.46,-.32,z,.92,.64,.19)
            for x in (-.27,-.13):
                self.dot((x,.325,z+.105),1.3)

    def hub(self):
        self.ring(0,0,.02,.68,color=GHOST,n=6)
        self.ring(0,0,.33,.68,n=6,fill='#1d374b')
        for a in range(6):
            x,y=.68*cos(a*pi/3),.68*sin(a*pi/3)
            self.path([(x,y,.02),(x,y,.33)],GHOST)
            self.path([(x,y,.33),(0,0,.80)],self.ink)
        self.dot((0,0,.80),3)

    def terminal(self):
        self.box(-.52,-.24,0,1.04,.55,.08)
        front = [(-.55,-.16,.14),(.55,-.16,.14),(.55,-.16,.87),(-.55,-.16,.87)]
        self.path(front,self.ink,fill='#182f42')
        self.path([(-.34,-.15,.65),(-.20,-.15,.54),(-.34,-.15,.46)],AQUA)
        self.path([(-.10,-.15,.43),(.12,-.15,.43)],AQUA)

    def roster(self):
        for x,y,s in ((-.43,-.20,.78),(.39,-.20,.78),(0,.32,1)):
            self.ring(x,y,.03,.24*s,color=GHOST)
            self.path([(x-.16*s,y,.08),(x-.10*s,y,.39*s),(x+.10*s,y,.39*s),(x+.16*s,y,.08)],self.ink)
            self.dot((x,y,.59*s),max(2,round(self.s*.105*s)))

    def link(self, broken=False):
        for offset, z in ((-.28,.23),(.28,.45)):
            points=[(offset+.33*cos(a*pi/6),.1,.30*sin(a*pi/6)+z) for a in range(13)]
            self.path(points[2:-1] if broken else points,self.ink,width=2)
        self.dot((-.64,.1,.24),1.7); self.dot((.62,.1,.46),1.7)

    def shield(self):
        edge=[(-.52,0,.71),(0,0,.96),(.52,0,.71),(.40,0,.29),(0,0,.03),(-.40,0,.29)]
        self.path([(x,y-.16,z) for x,y,z in edge]+[(edge[0][0],-.16,edge[0][2])],GHOST)
        self.path(edge,self.ink,fill='#19384c')
        if self.ink == AQUA:
            self.path([(-.17,.01,.52),(-.03,.01,.37),(.24,.01,.64)],self.ink,width=2)
        else:
            self.path([(-.14,.01,.50),(.14,.01,.50)],GHOST)

    def scan(self):
        self.ring(0,0,.02,.67,color=GHOST)
        self.ring(0,0,.24,.48,color=self.ink)
        self.ring(0,0,.44,.28,color=GHOST)
        self.path([(0,0,.04),(0,0,.82)],self.ink)
        self.dot((0,0,.82),3)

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
        super().__init__(parent, width=1, height='81p', bg=BG, borderwidth=0,
                         highlightthickness=1, highlightbackground=LINE, highlightcolor=PURPLE,
                         takefocus=True)
        self.route = route
        self._action = on_action
        self._status = station_status(route, {})
        self._hover = self._focus = None
        self._boxes = []
        self._title = tkfont.Font(self, family='Microsoft YaHei UI', size=10, weight='bold')
        self._number = tkfont.Font(self, family='Microsoft YaHei UI', size=9)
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
        if status != self._status:
            self._status = status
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
        mid = h*.51
        self.create_rectangle(0,mid,w,h,fill='#0d1e2e',outline='')
        self.create_line(0,mid,w,mid,fill='#182f42')
        for dx in range(-int(h), w+int(h), max(20,round(h*.45))):
            self.create_line(dx,mid,dx+h*.55,h,fill='#162d3e')
        for frac in (.62,.79,.99):
            self.create_line(0,h*frac,w,h*frac,fill='#152d40')
        s = min(h*.295,w*.085)
        titles = ROUTES[self.route]
        wide = w >= self.winfo_pixels('450p')
        stations = []
        for i,(title,_action,_model,x,depth) in enumerate(titles):
            base_y = h*((.61 if wide else .465) + depth*.18)
            model_x = w*x
            if wide:
                label_width = max(self._title.measure(title),self._number.measure(self._status[i][0]))
                model_x = min(model_x-s*.95, w-label_width-8-s*1.86)
            stations.append((model_x,base_y))

        # All connectors are topology, not a live traffic/transfer indicator.
        edges = ((0,1),(0,2)) if self.route in ('people','fees') else ((0,1),(1,2))
        for index,(src,dest) in enumerate(edges):
            x1,y1 = stations[src]
            x2,y2 = stations[dest]
            lane = max(y1,y2) + s*(.20 + index*.20)
            if self.route in ('people','fees') and index:
                lane = max(y for _,y in stations) + s*.43
            route = [x1,y1,x1+s*.57,lane,x2-s*.68,lane,x2,y2]
            shadow = [value if pos%2==0 else value+3 for pos,value in enumerate(route)]
            self.create_line(shadow,fill='#091521',width=3)
            self.create_line(route,fill='#4b6584' if index else '#426579',width=1,
                             dash=(3,3) if self.route=='recovery' and index else None,tags='topology')
            if self.route in ('manage','gateway','activity'):
                x = (x1+x2)*.5
                self.create_line(x-3,lane-3,x+1,lane,x-3,lane+3,fill='#698498')
        has_focus = str(self.tk.call('focus')) == str(self)
        for i,((title,_,shape,_,_), (x,y), (value,color)) in enumerate(zip(titles,stations,self._status)):
            # Resting nodes remain visible in the empty state; only verified facts
            # receive the bright data accent.
            tag = 'station'+str(i)
            model = _Model(self,x,y,s,color,tag)
            hover = i == self._hover or has_focus and i == self._focus
            pad = .84
            plane=[(-pad,-pad,-.1),(pad,-pad,-.1),(pad,pad,-.1),(-pad,pad,-.1)]
            model.path([(a,b,z-.13) for a,b,z in plane], '#102232',fill='#08141e')
            model.path(plane,color if hover else '#314b60',fill='#132a3b')
            if shape == 'split':
                model.link(broken=True)
            else:
                getattr(model,shape)()
            model.dot((pad,pad,-.11),2, color if hover else '#668297')
            if wide:
                tx,ty,anchor = x+s*1.86,y-s*.72,'w'
                label_width=max(self._title.measure(title),self._number.measure(value)+10)
                box=(x-s*1.8, y-s*1.08, tx+label_width+7, y+s*.67)
            else:
                tx,ty,anchor = x,h*.67,'center'
                half_width=min(w*.155,max(s*1.79,self._title.measure(title)/2+6,self._number.measure(value)/2+6))
                box=(x-half_width,y-s*1.25,x+half_width,h-2)
            self.create_text(tx,ty,text=title,fill=WHITE if hover else '#d5e9f1',anchor=anchor,
                             font=self._title,tags=(tag,'station_title'))
            self.create_text(tx,ty+self._title.metrics('linespace')+1,text=value,fill=color,anchor=anchor,
                             font=self._number,tags=(tag,'station_status'))
            self._boxes.append(box)
            if i == self._focus and has_focus:
                self.create_rectangle(*box,outline=PURPLE,dash=(3,3))
