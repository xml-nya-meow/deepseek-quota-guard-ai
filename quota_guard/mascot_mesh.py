"""Interactive relief sculpture of Feiyu, drawn from vertices with native Tk."""
from base64 import b64decode
from binascii import crc32
from functools import lru_cache
from hashlib import blake2s
from math import cos, exp, hypot, pi, sin
from pathlib import Path
import gzip
import json
import struct
from time import monotonic
import tkinter as tk
from tkinter import font as tkfont
from zlib import compress


BG = '#071523'
STATE_COLORS = {'within':'#5dddcf','crossed':'#ffae74','pending':'#ffd384',
                'unknown':'#aaacf8','skipped':'#8499b0'}
SOURCE = Path(__file__).resolve().parent/'assets/feiyu-mesh.json.gz'


@lru_cache(maxsize=1)
def load_mesh():
    with gzip.open(SOURCE, 'rt', encoding='utf-8') as stream:
        model=json.load(stream)
    if model['format'] != 2:
        raise ValueError('不支持的角色网格版本')
    model['vertices']=[((x-512)/1024,(y-565)/1024,(z-128)/1024) for x,y,z in model['vertices']]
    for region in model['details']:
        region['mips'] = [(width,height,b64decode(data)) for width,height,data in region['mips']]
    return model


@lru_cache(maxsize=40)
def _detail_png(name, width, height):
    """Sample the separately modelled local surface, retaining edge transparency."""
    layer = next(part for part in load_mesh()['details'] if part['name']==name)
    levels = layer['mips']
    sw,sh,pixels = min((level for level in levels if level[0]>=width and level[1]>=height),
                        key=lambda level:level[0], default=levels[0])
    def steps(src, dest):
        result=[]
        for i in range(dest):
            p=max(0,min(src-1,(i+.5)*src/dest-.5))
            base=int(p)
            result.append((base,min(src-1,base+1),round(256*(p-base))))
        return result
    cols,rows=steps(sw,width),steps(sh,height)
    data=bytearray()
    for y0,y1,fy in rows:
        data.append(0)
        for x0,x1,fx in cols:
            a=(y0*sw+x0)*4; b=(y0*sw+x1)*4
            c=(y1*sw+x0)*4; d=(y1*sw+x1)*4
            if pixels[a+3]==pixels[b+3]==pixels[c+3]==pixels[d+3]==0:
                data.extend(b'\0\0\0\0')
                continue
            w0=(256-fx)*(256-fy); w1=fx*(256-fy); w2=(256-fx)*fy; w3=fx*fy
            rgba=[(pixels[a+k]*w0+pixels[b+k]*w1+pixels[c+k]*w2+pixels[d+k]*w3+32768)>>16
                  for k in range(4)]
            alpha=rgba[3]
            if 0<alpha<255:
                for k in range(3):
                    rgba[k]=min(255,(rgba[k]*255+alpha//2)//alpha)
            data.extend(rgba)
    def chunk(kind, payload):
        return struct.pack('!I',len(payload))+kind+payload+struct.pack('!I',crc32(kind+payload)&0xffffffff)
    return (b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('!2I5B',width,height,8,6,0,0,0))+
            chunk(b'IDAT',compress(data,2))+chunk(b'IEND',b''))


def mix(a,b,t):
    return '#%02x%02x%02x'%tuple(round(int(a[i:i+2],16)*(1-t)+int(b[i:i+2],16)*t) for i in (1,3,5))


class MascotMesh(tk.Canvas):
    """The selected stable identity is reported to the UI; this view only navigates."""
    INITIAL_YAW = -.035
    INITIAL_PITCH = .012
    PULSE_SECONDS = 3.2
    POSE_INTERVAL = 1 / 12

    def __init__(self,parent,*,on_select=None,animated=True,height=300):
        super().__init__(parent,width=1,height=height,bg=BG,borderwidth=0,highlightthickness=0,takefocus=True)
        self.mesh=load_mesh()
        self.on_select,self.animated=on_select,bool(animated)
        self.members,self.anchors={},{}
        self.selected=None
        self.yaw,self.pitch=self.INITIAL_YAW,self.INITIAL_PITCH
        self._label_font=tkfont.Font(self,family='Microsoft YaHei UI',size=9)
        self._timer=self._drag=self._view=None
        self._scheduler=self._root()
        self._members_dirty=False
        self._hits=[]
        self._time0=monotonic()
        self._active_until=0.0
        self._last_pose_paint=0.0
        self._items=[]
        self._detail_items={}
        self._detail_photos={}
        # Tk's transparent PNG painting can replay every intersecting polygon.
        # A small independent surface animates without invalidating the portrait.
        self._pulse=tk.Canvas(self,width=54,height=10,bg=BG,borderwidth=0,highlightthickness=0,
                              takefocus=False)
        self._pulse.place(relx=0,rely=1,x=6,y=-5,anchor='sw')
        self._pulse_path=self._pulse.create_line(0,5,54,5,fill='#55c9cf',width=1)
        self.bind('<Map>',self._opened)
        self.bind('<Configure>',self._schedule)
        self.bind('<Unmap>',self._stop)
        self.bind('<Destroy>',self._stop)
        self.bind('<ButtonPress-1>',self._press)
        self.bind('<B1-Motion>',self._move)
        self.bind('<ButtonRelease-1>',self._release)
        self.bind('<Double-Button-1>',lambda _:self.reset_view())
        self.bind('<Home>',lambda _:self.reset_view())
        self.bind('<Left>',lambda _:self._rotate(-.055,0))
        self.bind('<Right>',lambda _:self._rotate(.055,0))
        self.bind('<Up>',lambda _:self._rotate(0,.05))
        self.bind('<Down>',lambda _:self._rotate(0,-.05))
        self.bind('<space>',lambda _:self.set_animated(not self.animated))

    def set_members(self,records,selected=None):
        data={str(r['key']):(str(r.get('name') or r['key']),str(r.get('state') or 'unknown'),
                            str(r['amount']) if r.get('amount') is not None else '')
              for r in records if r.get('key') is not None and str(r['key'])}
        selected=str(selected) if selected is not None else self.selected
        selected=selected if selected in data else None
        if data==self.members and selected==self.selected:
            return
        self.selected,self.members=selected,data
        # Markers live around the character rather than covering her eyes or the rice.
        self.anchors={}
        for k in data:
            n=int.from_bytes(blake2s(k.encode(),digest_size=4).digest(),'big')
            self.anchors[k]=(2*pi*(n & 65535)/65536,.99+.15*(n>>16)/65535)
        self._update_members()

    def select_member(self,key):
        self.selected=str(key) if str(key) in self.members else None
        self._update_members()

    def set_animated(self,enabled):
        if bool(enabled)==self.animated:
            return
        self.animated=bool(enabled)
        self._active_until=monotonic()+self.PULSE_SECONDS if enabled else 0.0
        self.event_generate('<<MascotMotionChanged>>')
        self._schedule()

    def reset_view(self):
        self.yaw,self.pitch=self.INITIAL_YAW,self.INITIAL_PITCH
        self._wake_motion()
        self._schedule()

    def _rotate(self,dx,dy):
        self.yaw=max(-.245,min(.245,self.yaw+dx))
        self.pitch=max(-.15,min(.15,self.pitch+dy))
        self._wake_motion()
        self._schedule(coalesce=True)

    def _press(self,e):
        self.focus_set()
        self._wake_motion()
        self._schedule(coalesce=True)
        self._drag=(e.x,e.y,e.x,e.y,False)

    def _move(self,e):
        if self._drag:
            x,y,u,v,moved=self._drag
            moved=moved or hypot(e.x-x,e.y-y)>4
            if moved:
                self._rotate((e.x-u)*.0034,(e.y-v)*.0027)
            self._drag=(x,y,e.x,e.y,moved)

    def _release(self,e):
        if self._drag and not self._drag[-1]:
            for x0,y0,x1,y1,key in reversed(self._hits):
                if x0<=e.x<=x1 and y0<=e.y<=y1:
                    self.select_member(key)
                    if self.on_select: self.on_select(key)
                    break
        self._drag=None

    def _stop(self,_event=None):
        if self._timer is not None:
            self._scheduler.after_cancel(self._timer)
            self._timer=None
        if _event is not None and _event.type==tk.EventType.Destroy and _event.widget is self:
            self._detail_photos.clear()

    def _wake_motion(self):
        if self.animated:
            self._active_until=monotonic()+self.PULSE_SECONDS

    def _opened(self,_event):
        self._wake_motion()
        self._schedule()

    def _schedule(self,_event=None,*,coalesce=False):
        self._stop()
        if self.winfo_viewable():
            delay=max(0,round(1000*(self._last_pose_paint+self.POSE_INTERVAL-monotonic()))) if coalesce else 0
            self._timer=(self._scheduler.after(delay,self._frame) if delay
                         else self._scheduler.after_idle(self._frame))

    def _frame(self):
        self._timer=None
        if not self.winfo_viewable() or min(self.winfo_width(),self.winfo_height())<15:
            return
        w,h=self.winfo_width(),self.winfo_height()
        camera=(w,h,self.yaw,self.pitch)
        if camera!=self._view:
            if camera[:2]!=(self._view or ())[:2]:
                self._field(w,h)
            self._view=camera
            self._figure(w,h)
            self._last_pose_paint=monotonic()
            self._update_members()
            self._lights(w,h,0.)
        elif self._members_dirty:
            self._update_members()
        now=monotonic()
        if self.animated and now<self._active_until:
            phase=now-self._time0
            points=[]
            for x in range(0,55,3):
                points.extend((x,5+3.5*sin(x*.19-phase*1.55)*sin(pi*x/54)**2))
            self._pulse.coords(self._pulse_path,*points)
            delay=min(190,max(1,round(1000*(self._active_until-now))))
            self._timer=self._scheduler.after(delay,self._frame)
        else:
            self._pulse.coords(self._pulse_path,0,5,54,5)

    def _field(self,w,h):
        self.delete('field')
        def oval(box,**kwargs): self.create_oval(*box,tags='field',**kwargs)
        def line(*args,**kwargs): self.create_line(*args,tags='field',**kwargs)
        cx,cy=w*.50,h*.52
        radius=min(w*.39,h*.72)
        for i in range(23):
            t=i/23
            rx=radius*(1.50-t); ry=h*(.91-.65*t)
            oval((cx-rx,cy-ry,cx+rx,cy+ry),outline='',fill=mix(BG,'#123553',t*.83))
        # The broken polar reticle and its depth-shifted orbit form the field
        # behind the sculpture. Only background geometry is resized here.
        for r,ink,offset in ((1.,'#215076',0),(.91,'#254964',18),(1.10,'#203953',57)):
            for start,end in ((8,77),(102,163),(187,243),(266,345)):
                coords=[]
                for degree in range(start,end+1,3):
                    a=(degree+offset)*pi/180
                    coords.extend((cx+radius*r*cos(a),cy+h*.395*r*sin(a)-.12*radius*cos(a)))
                line(*coords,fill=ink)
        for i in range(84):
            a=i*2*pi/84
            r=1.042 if i%7 else 1.081
            x,y=radius*cos(a),h*.395*sin(a)-.12*radius*cos(a)
            line(cx+x,cy+y,cx+x*r,cy+y*r,fill='#346589' if i%7==0 else '#1e3c58')
        for side in (-1,1):
            for j in range(4):
                points=[]
                for i in range(22):
                    t=i/21; x=(.056+.35*t)*w
                    v=.68+.10*sin(t*pi*1.35+j*.16)+.026*j
                    points.extend((x if side<0 else w-x,h*v))
                line(*points,fill=mix('#10283b','#285474',.2+j*.10))
        for i in range(86):
            x=((147*i+81)%997)/997*w; y=((i*i*37+123)%761)/761*h
            s=1.5 if i%9==0 else .8
            oval((x,y,x+s,y+s),fill='#507795' if i%9==0 else '#28415b',outline='')
        self.tag_lower('field')

    def _figure(self,w,h):
        scale=min(w*.66,h*.804)
        cx,cy=w*.5,h*.49
        sy,cyaw,sp,cp=sin(self.yaw),cos(self.yaw),sin(self.pitch),cos(self.pitch)
        points=[]
        for x,y,z in self.mesh['vertices']:
            u=x*cyaw+z*sy
            depth=z*cyaw-x*sy
            v=y*cp-depth*sp
            factor=2.6/(2.6-depth*.35)
            points.append((cx+scale*u*factor,cy+scale*v*factor))
        index=0
        for surface in self.mesh['surfaces']:
            color,*vertices=surface
            coords=[v for i in vertices for v in points[i]]
            if index==len(self._items):
                c=self.mesh['colors'][color]
                item=self.create_polygon(*coords,fill=c,outline=c,width=.40,tags='figure')
                self._items.append(item)
            else: self.coords(self._items[index],*coords)
            index+=1
        for a,b,c in self.mesh['wire']:
            coords=(*points[a],*points[b])
            if index==len(self._items):
                self._items.append(self.create_line(*coords,fill=c,width=.75,tags='figure'))
            else: self.coords(self._items[index],*coords)
            index+=1
        for i,c in self.mesh['points']:
            x,y=points[i];r=.7 if scale<200 else .91
            coords=(x-r,y-r,x+r,y+r)
            if index==len(self._items):
                self._items.append(self.create_oval(*coords,fill=c,outline='',tags='figure'))
            else: self.coords(self._items[index],*coords)
            index+=1
        for layer in self.mesh['details']:
            left,top,right,bottom=layer['bounds']
            midx,midy=(left+right)*.5,(top+bottom)*.5
            def bump(x,y,rx,ry):
                return exp(-((midx-x)/rx)**2-((midy-y)/ry)**2)
            depth=(.028+.19*bump(.5,.55,.38,.38)+.058*bump(.5,.65,.071,.063)
                   +.13*bump(.5,.99,.26,.13)+.045*bump(.24,.86,.14,.12)
                   +.045*bump(.76,.86,.14,.12)-.125)
            u=midx-.5; v=midy-565/1024
            rz=depth*cyaw-u*sy
            factor=2.6/(2.6-rz*.35)
            px=cx+scale*(u*cyaw+depth*sy)*factor
            py=cy+scale*(v*cp-rz*sp)*factor
            width=max(1,round((right-left)*scale*cyaw*factor))
            height=max(1,round((bottom-top)*scale*cp*factor))
            name=layer['name']
            previous=self._detail_photos.get(name)
            if previous is None or previous[:2]!=(width,height):
                photo=tk.PhotoImage(master=self,data=_detail_png(name,width,height),format='png')
                self._detail_photos[name]=(width,height,photo)
                if name not in self._detail_items:
                    self._detail_items[name]=self.create_image(px,py,image=photo,tags=('figure','feature'))
                else:
                    self.itemconfigure(self._detail_items[name],image=photo)
            self.coords(self._detail_items[name],px,py)

    def _lights(self,w,h,phase):
        self.delete('light')
        for i,color in ((0,'#69edec'),(1,'#a5a1ff'),(2,'#76afdc')):
            a=phase*.075+(i+.11)*2*pi/3
            radius=min(w*.39,h*.72)
            x=w*.5+radius*cos(a);y=h*.52+h*.395*sin(a)-.12*radius*cos(a)
            self.create_oval(x-4,y-4,x+4,y+4,outline=mix(BG,color,.42),tags='light')
            self.create_oval(x-1.6,y-1.6,x+1.6,y+1.6,outline='',fill=color,tags='light')
        self.tag_lower('light','figure')

    def _update_members(self):
        self.delete('members')
        self._hits=[]
        if not self.winfo_viewable() or self.winfo_width()<30:
            self._members_dirty=True
            return
        self._members_dirty=False
        w,h=self.winfo_width(),self.winfo_height()
        priority={'crossed':0,'pending':1,'unknown':2,'within':3,'skipped':4}
        keys=sorted(self.members,key=lambda k:(k!=self.selected,priority.get(self.members[k][1],2),k))
        labels=keys[:min(4 if w>=500 else 2,max(1,int(h//58)))]
        r=min(w*.39,h*.72)
        points={}
        for key in reversed(keys):
            angle,mag=self.anchors[key]
            x=w*.50+r*cos(angle)*mag
            y=h*.52+h*.395*sin(angle)*mag-.12*r*cos(angle)*mag
            points[key]=(x,y)
            color=STATE_COLORS.get(self.members[key][1],STATE_COLORS['unknown'])
            d=3.3 if key in labels else 1.8
            if key in labels:
                self.create_oval(x-6,y-6,x+6,y+6,outline=mix(BG,color,.53),tags='members')
            if key==self.selected:
                self.create_oval(x-8.5,y-8.5,x+8.5,y+8.5,outline=color,
                                 dash=(3,2),tags='members')
            self.create_oval(x-d,y-d,x+d,y+d,outline='',fill=color,tags='members')
            self._hits.append((x-5,y-5,x+5,y+5,key))
        if w<160: return
        slots=[(.038,.19),(.962,.24),(.038,.77),(.962,.82)]
        for key in labels:
            x,y=points[key]
            sx,sy=min(slots,key=lambda s:hypot(x-s[0]*w,y-s[1]*h))
            slots.remove((sx,sy))
            tx,ty=sx*w,sy*h
            name,state,amount=self.members[key]
            color=STATE_COLORS.get(state,STATE_COLORS['unknown'])
            available=max(40,min(135,int(w*.19)))
            if self._label_font.measure(name)>available:
                name=name[:28]
                while len(name)>1 and self._label_font.measure(name+'…')>available: name=name[:-1]
                name+='…'
            if self._label_font.measure(amount)>available: amount=''
            span=max(self._label_font.measure(name),self._label_font.measure(amount))+10
            x0,x1=(tx,tx+span) if sx<.5 else (tx-span,tx)
            y0,y1=ty-10,ty+(24 if amount else 10)
            edge=x1 if sx<.5 else x0
            # Keep callout leaders in their own layer beneath the portrait.
            callout=self.create_line(x,y,edge+(8 if sx<.5 else -8),ty,edge,ty,fill=mix(BG,color,.58),tags='members')
            if self._items: self.tag_lower(callout,'figure')
            self.create_rectangle(x0,y0,x1,y1,fill='#0b2135',
                                  outline=mix('#234157',color,.58) if key==self.selected else '#234157',tags='members')
            self.create_line(x0,y0,x0,y1,fill=color,width=2,tags='members')
            self.create_text(x0+5,ty,text=name,anchor='w',fill='#e3f5fc',font=self._label_font,tags='members')
            if amount:
                self.create_text(x0+5,ty+14,text=amount,anchor='w',fill=color,font=('Consolas',9),tags='members')
            self._hits.append((x0,y0,x1,y1,key))
