"""Bake the original Feiyu character into palette surfaces and a relief mesh.

Verified build environment: Python 3.12, Pillow 12.3.0 and NumPy 2.3.5.
From the repository root run: python tools/build_mascot_mesh.py

Input: docs/art-source/feiyu-character.png (original transparent character).
Output: quota_guard/assets/feiyu-mesh.json.gz. It contains quantized vertices,
color regions, edges, point samples and five premultiplied detail layers for
the face, headband, two fin ornaments and bowl lip. The desktop application
resamples those layers locally and projects the geometry in Tk.
"""
from collections import defaultdict
from base64 import b64encode
import gzip
import json
import math
from pathlib import Path
import random

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT/'docs/art-source/feiyu-character.png'
DEST = ROOT/'quota_guard/assets/feiyu-mesh.json.gz'
SIZE = 400
randomizer = random.Random(48173)


def separate_edges(pixels):
    edges = defaultdict(lambda: defaultdict(list))
    rows, cols = pixels.shape
    for y in range(rows):
        for x in range(cols):
            n = int(pixels[y,x])
            if n < 0:
                continue
            group = edges[n]
            if y==0 or pixels[y-1,x]!=n: group[x,y].append((x+1,y))
            if x==cols-1 or pixels[y,x+1]!=n: group[x+1,y].append((x+1,y+1))
            if y==rows-1 or pixels[y+1,x]!=n: group[x+1,y+1].append((x,y+1))
            if x==0 or pixels[y,x-1]!=n: group[x,y+1].append((x,y))
    return edges


def simplify(points, epsilon=.51):
    if len(points)<3:
        return points
    x,y=points[0]; dx=points[-1][0]-x;dy=points[-1][1]-y
    length=math.hypot(dx,dy)
    distance=(lambda p: abs(dx*(p[1]-y)-dy*(p[0]-x))/length) if length else (lambda p: math.hypot(p[0]-x,p[1]-y))
    i=max(range(1,len(points)-1),key=lambda j: distance(points[j]))
    if distance(points[i])<=epsilon:
        return [points[0],points[-1]]
    return simplify(points[:i+1],epsilon)[:-1]+simplify(points[i:],epsilon)


def boundaries(edges):
    result=[]
    for color,adj in edges.items():
        while adj:
            first=next(iter(adj))
            path=[first]
            while path[-1] in adj:
                a=path[-1]
                b=adj[a].pop()
                if not adj[a]: del adj[a]
                path.append(b)
                if b==first: break
            area=sum(a[0]*b[1]-a[1]*b[0] for a,b in zip(path,path[1:]))*.5
            if area < 6.0: continue
            simple=simplify(path)[:-1]
            if len(simple)>=3:
                result.append((area,color,simple))
    return sorted(result,reverse=True)


def relief(x,y):
    def bump(cx,cy,rx,ry):
        return math.exp(-((x-cx)/rx)**2-((y-cy)/ry)**2)
    return (.028 + .19*bump(.5,.55,.38,.38) + .058*bump(.5,.65,.071,.063) +
            .13*bump(.5,.99,.26,.13) + .045*bump(.24,.86,.14,.12) + .045*bump(.76,.86,.14,.12))


def region_palette(rgba):
    # Equalize colour *families* when choosing centres. The very small rose
    # mouth and the cyan eye highlights should survive a mostly blue image.
    opaque=rgba[rgba[:,:,3]>=130,:3].astype(int)
    buckets=(opaque//8).clip(0,31)
    ids=buckets[:,0]*1024+buckets[:,1]*32+buckets[:,2]
    codes,freq=np.unique(ids,return_counts=True)
    rgb=np.array([codes//1024,(codes//32)%32,codes%32]).T*8+4
    weights=freq.astype(float)**.66
    centres=[rgb[np.argmax(weights)]]
    dist=np.full(len(rgb),np.inf)
    for i in range(1,37):
        dist=np.minimum(dist,((rgb-centres[-1])**2).sum(axis=1))
        centres.append(rgb[np.argmax(dist*weights**.57)])
    centres=np.asarray(centres,dtype=float)
    for i in range(12):
        rank=((rgb[:,None]-centres[None,:])**2).sum(axis=2).argmin(axis=1)
        for j in range(len(centres)):
            members=(rank==j)
            if members.any(): centres[j]=np.average(rgb[members],axis=0,weights=weights[members])
    lut=np.zeros(32768,dtype=np.uint8)
    lut[codes]=((rgb[:,None]-centres[None,:])**2).sum(axis=2).argmin(axis=1)
    quant=rgba[:,:,:3].astype(int)//8
    labels=lut[quant[:,:,0]*1024+quant[:,:,1]*32+quant[:,:,2]]
    return labels,['#%02x%02x%02x'%tuple(p) for p in centres.round().astype(int)]


def facial_surfaces(original):
    """Preserve subpixel eyelids, blush and the rice-bowl lip as local relief layers."""
    zones = {
        'face': [(.277,.555),(.307,.487),(.351,.451),(.402,.458),(.470,.489),(.526,.506),
                 (.554,.425),(.612,.400),(.676,.421),(.711,.488),(.702,.592),(.665,.684),
                 (.641,.737),(.564,.801),(.507,.818),(.438,.802),(.360,.766),(.316,.701)],
        'headband': [(.133,.529),(.138,.393),(.165,.288),(.216,.211),(.302,.157),(.365,.123),
                     (.448,.108),(.514,.121),(.593,.119),(.706,.131),(.779,.194),(.825,.277),
                     (.856,.400),(.822,.453),(.759,.451),(.714,.329),(.638,.251),(.542,.224),
                     (.437,.217),(.343,.260),(.271,.329),(.225,.466),(.210,.531)],
        'left-fin': [(.048,.529),(.205,.484),(.198,.569),(.166,.641),(.106,.634),(.06,.593)],
        'right-fin': [(.747,.445),(.827,.448),(.955,.453),(.945,.547),(.805,.596),(.772,.583)],
        'rice': [(.223,.955),(.270,.918),(.389,.887),(.510,.882),(.648,.896),(.724,.926),
                 (.754,.968),(.736,.998),(.647,.995),(.498,.993),(.355,.995),(.239,.998)],
    }
    output = []
    width, height = original.size
    for name, path in zones.items():
        mask = Image.new('L', original.size, 0)
        ImageDraw.Draw(mask).polygon([(round(x*width),round(y*height)) for x,y in path], fill=255)
        mask = ImageChops.multiply(original.getchannel('A'),mask.filter(ImageFilter.GaussianBlur(2.6)))
        if name=='headband':
            r,g,b,_=np.asarray(original).astype(int).transpose((2,0,1))
            fabric=(r>=115)&(g>=105)&(b>115)&(r>b*.76)&(g>b*.71)
            material=Image.fromarray((fabric*255).astype('uint8')).filter(ImageFilter.MaxFilter(3))
            mask=ImageChops.multiply(mask,material.filter(ImageFilter.GaussianBlur(.45)))
        bounds = mask.getbbox()
        layer = original.copy()
        layer.putalpha(mask)
        layer = layer.crop(bounds)
        # Pre-filter for small displays. Alpha is premultiplied before resampling
        # to avoid a dark halo around a white ear or the lip of the metal bowl.
        mips = []
        for ratio in (1,.5,.25):
            size = tuple(max(1,round(n*ratio)) for n in layer.size)
            mip = layer.convert('RGBa').resize(size, Image.Resampling.LANCZOS)
            mips.append([*size,b64encode(mip.tobytes()).decode('ascii')])
        output.append({'name':name,'bounds':[bounds[0]/width,bounds[1]/height,
                      bounds[2]/width,bounds[3]/height],'mips':mips})
    return output


def bake():
    original=Image.open(SOURCE).convert('RGBA')
    image=original.resize((SIZE,SIZE),Image.Resampling.LANCZOS)
    rgba=np.asarray(image)
    indexed,colors=region_palette(rgba)
    indices=np.array(Image.fromarray(indexed).filter(ImageFilter.ModeFilter(5)),dtype=int)
    indices[rgba[:,:,3]<130]=-1
    model={'format':2,'vertices':[],'colors':colors,'surfaces':[],'wire':[],'points':[],
           'details':facial_surfaces(original)}
    vertices={}

    def point(x,y):
        px,py=round(x*1024),round(y*1024)
        pos=(px,py)
        if pos not in vertices:
            vertices[pos]=len(model['vertices'])
            model['vertices'].append([px,py,round(relief(x,y)*1024)])
        return vertices[pos]

    def painted(color, points):
        if color not in colors: colors.append(color)
        model['surfaces'].append([colors.index(color),*[point(x,y) for x,y in points]])

    # The original square badge crops the lower edge of the bowl. Continue
    # that specific metal bowl, cuffs and fingers below its original crop.
    painted('#152449',[(.09,.985),(.19,.94),(.32,.99),(.41,1.055),(.59,1.056),
                        (.72,.99),(.82,.955),(.90,.985),(.87,1.05),(.72,1.09),(.27,1.09),(.12,1.045)])
    for side in (-1,1):
        hand=[(.155,.974),(.188,.927),(.227,.924),(.29,.96),(.34,1.01),(.36,1.055),
              (.328,1.078),(.26,1.063),(.202,1.039),(.166,1.02)]
        painted('#f5d6ce',[(x if side<0 else 1-x,y) for x,y in hand])
    painted('#11203d',[(.233,.969),(.738,.969),(.713,1.049),(.673,1.104),(.601,1.138),
                        (.516,1.154),(.428,1.153),(.351,1.131),(.287,1.096),(.251,1.048)])
    painted('#7489af',[(.239,.969),(.732,.969),(.703,1.050),(.665,1.099),(.597,1.131),
                       (.513,1.147),(.43,1.146),(.35,1.123),(.29,1.09),(.256,1.045)])
    painted('#aabed7',[(.269,.994),(.347,1.007),(.375,1.085),(.421,1.141),(.35,1.121),(.294,1.088)])
    painted('#cad6e9',[(.35,1.005),(.383,1.01),(.41,1.095),(.444,1.143),(.422,1.14),(.375,1.08)])
    painted('#536a98',[(.627,.99),(.714,.98),(.698,1.05),(.66,1.097),(.595,1.128),(.561,1.133)])
    painted('#99d9e5',[(.662,1.004),(.681,.990),(.657,1.069),(.620,1.104),(.601,1.112),(.635,1.073)])
    painted('#ddeaf4',[(.296,1.027),(.304,1.031),(.330,1.079),(.348,1.102),(.336,1.094)])
    for _,color,path in boundaries(separate_edges(indices)):
        model['surfaces'].append([color,*[point(x/SIZE,y/SIZE) for x,y in path]])

    # Keep the character's small eye catchlights and blush recognisable even
    # at 200-pixel height. These landmarks are traced from the original.
    for x,y,rx,ry in ((.390,.587,.005,.004),(.410,.591,.004,.005),
                       (.595,.536,.005,.005),(.615,.530,.005,.007)):
        painted('#f9f9ff',[(x+rx*math.cos(i*math.tau/10),y+ry*math.sin(i*math.tau/10)) for i in range(10)])
    for x,y in ((.385,.679),(.393,.676),(.401,.674),(.623,.621),(.631,.617),(.639,.613)):
        painted('#efaab3',[(x-.003,y+.007),(x+.004,y-.006),(x+.005,y-.005),(x-.002,y+.007)])

    def fabric(x,y):
        if x<0 or y<0 or x>=SIZE or y>=SIZE: return False
        r,g,b,a=(int(n) for n in rgba[round(y),round(x)])
        eye_zone=(.30*SIZE<x<.70*SIZE and .48*SIZE<y<.70*SIZE)
        return a>230 and b>r*1.27 and b>g*.93 and not eye_zone and b>70

    def tint(x,y,t):
        r,g,b,_=rgba[round(y),round(x)]
        light=(123,226,255) if x<SIZE*.58 else (179,182,255)
        return '#%02x%02x%02x'%tuple(round(float(a)*(1-t)+l*t) for a,l in zip((r,g,b),light))

    step=15
    grid={}
    for iy in range(1,SIZE//step):
        for ix in range(1,SIZE//step):
            x=ix*step+randomizer.uniform(-3.8,3.8);y=iy*step+randomizer.uniform(-3.8,3.8)
            if fabric(x,y): grid[ix,iy]=(x,y)
    for (ix,iy),(x,y) in grid.items():
        for target in ((ix+1,iy),(ix,iy+1),(ix+1,iy+1) if (ix+iy)%2 else (ix-1,iy+1)):
            if target not in grid: continue
            a,b=grid[target]
            mx,my=(a+x)*.5,(b+y)*.5
            if not all(fabric(x+(a-x)*f,y+(b-y)*f) for f in (.25,.5,.75)): continue
            edge_color=tint(mx,my,.16+.20*randomizer.random())
            model['wire'].append([point(x/SIZE,y/SIZE),point(a/SIZE,b/SIZE),edge_color])
        if randomizer.random()<.79:
            model['points'].append([point(x/SIZE,y/SIZE),tint(x,y,randomizer.uniform(.36,.85))])
    payload=json.dumps(model,separators=(',',':'),ensure_ascii=False).encode()
    DEST.write_bytes(gzip.compress(payload,compresslevel=9,mtime=0))
    print(f"{len(model['surfaces'])} surfaces, {len(model['wire'])} edges, {len(model['points'])} nodes, {DEST.stat().st_size} bytes")


if __name__=='__main__':
    bake()
