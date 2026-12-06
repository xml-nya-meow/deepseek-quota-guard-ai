"""Measure the local Tk character while active, idle and minimized, with no ledger."""
import argparse
import ctypes
from ctypes import wintypes
import json
import math
from pathlib import Path
import platform
import sys
import time
import tkinter as tk

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quota_guard.mascot_mesh import MascotMesh


class MeasuredMascot(MascotMesh):
    frames = 0
    poses = 0

    def _frame(self):
        self.frames += 1
        super()._frame()

    def _figure(self, width, height):
        self.poses += 1
        super()._figure(width, height)


def rss_bytes():
    if sys.platform != 'win32':
        return None
    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [('cb',wintypes.DWORD),('PageFaultCount',wintypes.DWORD)] + [
            (name,ctypes.c_size_t) for name in ('PeakWorkingSetSize','WorkingSetSize',
                'QuotaPeakPagedPoolUsage','QuotaPagedPoolUsage','QuotaPeakNonPagedPoolUsage',
                'QuotaNonPagedPoolUsage','PagefileUsage','PeakPagefileUsage')]
    counters=ProcessMemoryCounters()
    counters.cb=ctypes.sizeof(counters)
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.GetCurrentProcess.restype=wintypes.HANDLE
    psapi=ctypes.WinDLL('psapi',use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes=[wintypes.HANDLE,ctypes.POINTER(ProcessMemoryCounters),wintypes.DWORD]
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(),ctypes.byref(counters),counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return counters.WorkingSetSize


def run():
    root=tk.Tk()
    root.geometry('640x280')
    root.title('额度管理器 · 本地角色资源测量')
    model=MeasuredMascot(root)
    model.pack(fill='both',expand=True)
    def wait(seconds):
        root.after(round(seconds*1000),root.quit)
        root.mainloop()
    def observe(seconds):
        before=rss_bytes()
        frames,poses=model.frames,model.poses
        clock,cpu=time.perf_counter(),time.process_time()
        wait(seconds)
        wall=time.perf_counter()-clock
        elapsed=time.process_time()-cpu
        return dict(wall_seconds=round(wall,3),process_cpu_seconds=round(elapsed,4),
                    one_core_percent=round(100*elapsed/wall,2),rss_before_bytes=before,
                    rss_after_bytes=rss_bytes(),frame_callbacks=model.frames-frames,
                    pose_renders=model.poses-poses,callback_scheduled_at_end=model._timer is not None)
    try:
        root.update()
        wait(model.PULSE_SECONDS+.6)
        result={'platform':platform.system()+' '+platform.release(),'python':platform.python_version(),
                'tk':root.tk.call('info','patchlevel'),'viewport':[model.winfo_width(),model.winfo_height()],
                'pulse_seconds':model.PULSE_SECONDS,'pose_limit_fps':round(1/model.POSE_INTERVAL)}
        result['stationary']=observe(10)
        root.iconify()
        root.update()
        result['minimized']=observe(10)
        root.deiconify()
        root.update()
        result['restored_with_pulse']=model._timer is not None
        wait(model.PULSE_SECONDS+.5)
        result['restored_sleeps']=model._timer is None
        model.event_generate('<ButtonPress-1>',x=200,y=130)
        for i in range(48):
            root.after(i*16, lambda i=i:model.event_generate('<B1-Motion>',
                       x=200+round(72*math.sin(i*.13)),y=130+round(19*math.sin(i*.17))))
        root.after(790,lambda:model.event_generate('<ButtonRelease-1>',x=187,y=149))
        result['drag_48_motion_events']=observe(1.5)
        wait(model.PULSE_SECONDS+.4)
        result['post_drag_sleeps']=model._timer is None
        model.set_members([{'key':'offline','name':'离线示例','state':'within','amount':'¥1.50'}])
        root.update()
        result['new_reading_stays_asleep']=model._timer is None
        return result
    finally:
        root.destroy()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    options=parser.parse_args()
    report=json.dumps(run(), indent=2,ensure_ascii=False)
    if options.output:
        options.output.write_text(report+'\n',encoding='utf-8')
    print(report)
