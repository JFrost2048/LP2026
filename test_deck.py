import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path
import stepper_web as w


class MockIO:
    def __init__(self):
        self.log = []
        self.deadline = 0

    def spin(self, d):
        self.last = w.CLOCK()
        self.log.append(('power',d))

    def direction(self, value):
        self.sign = 1 if value else -1

    def pulses(self, n, dt):
        self.log.append(('axis', n*self.sign))
        self.deadline = w.CLOCK()+dt

    def busy(self):
        return w.CLOCK() < self.deadline

    def servo(self, us):
        self.log.append(('tone',us))

    def halt(self):
        self.log.append(('halt',0))
        self.deadline = 0


def mockdeck():
    w.LIB = Path(tempfile.mkdtemp())
    (w.LIB/'song.json').write_text('{"id":"song","frames":48000,"name":"Test.mp3"}')
    (w.LIB/'song.pcm').write_bytes(bytes(48000*4))
    w.AUDIO = [sys.executable,'-c','import sys,time\nwhile b:=sys.stdin.buffer.read(1920):time.sleep(0.01)']
    return w.Deck(MockIO())


class Tests(unittest.TestCase):
    def setUp(self):
        self.d = mockdeck()
        self.d.pos = self.d.span = -4000
        self.d.mm = 40
        self.d.work = 2
        self.j = dict(ids=['song'], start=2, end=40, pitch=.15, gap=3, duty=70,
                      rpm=w.LP, rate=100, settle=2, keep=False, ready=True)
        self.d.cal = dict(duty=70, rpm=w.LP)
        self.addCleanup(w.shutil.rmtree,w.LIB)

    def post(self, op, **kw):
        return self.d.command(op,dict(self.j,rev=self.d.rev,**kw))

    def test_plan(self):
        p=self.post('plan',ids=['song','song'])
        self.assertAlmostEqual(p['seconds'],8.6)
        self.assertAlmostEqual(p['speed'],5)
        self.assertEqual(p['steps'],72)
        self.assertTrue(p['fits'])
        self.assertFalse(self.post('plan',end=2.12)['fits'])

    def test_bounds(self):
        for kw in [dict(end=1),dict(start=-1),dict(duty=20),dict(ready=False),dict(end=41),dict(steps=-1,rate=2000)]:
            with self.assertRaises(ValueError):
                self.post('cut',**kw)
        with self.assertRaises(ValueError):
            self.post('jog',delta=-1)
        self.post('clear')
        with self.assertRaises(ValueError):
            self.post('cut')
        self.assertEqual(self.d.hw.log,[])

    def test_cycle(self):
        self.d.pos=self.d.span=-100
        self.d.mm=1
        self.d.work=.1
        self.j.update(start=.1,end=1,duty=2,rate=500)
        self.d.cal.update(duty=2)
        self.post('cut')
        with self.assertRaises(ValueError):
            self.post('jog',delta=-1)
        for _ in range(140):
            if not self.d.job:break
            time.sleep(.1)
        self.assertFalse(self.d.job)
        self.assertFalse(self.d.error,self.d.error)
        self.assertEqual(self.d.pos,0)
        self.assertEqual([a for a in self.d.hw.log if a[0]!='power'],
                         [('tone',1350),('axis',90),('tone',1600),('axis',-38),
                          ('tone',1350),('axis',48),('tone',0)])
        self.assertEqual(self.d.output,0)

    def test_one_trial(self):
        self.d.cal = None
        self.d.tested = 76
        self.j.update(duty=76,trial=True)
        with self.assertRaises(ValueError):
            self.post('cut')
        self.post('trial',estimate=19*60/35)
        for kw in [dict(duty=78),dict(ready=False),dict(end=1),dict(rpm=33)]:
            with self.assertRaises(ValueError):
                self.post('cut',**kw)
        with patch.object(self.d,'run'):
            self.post('cut')
            self.idle()
        self.assertIsNone(self.d.cal)
        with self.assertRaises(ValueError):
            self.post('cut')

    def test_abort(self):
        self.post('jog',delta=800)
        time.sleep(.1)
        self.post('stop')
        time.sleep(.1)
        self.assertIsNone(self.d.pos)
        self.assertEqual((self.d.span,self.d.mm,self.d.work),(-4000,40,2))
        self.assertIn(('halt',0),self.d.hw.log)

    def idle(self):
        for _ in range(120):
            if not self.d.job:
                break
            time.sleep(.01)
        self.assertFalse(self.d.job)
        self.assertFalse(self.d.error,self.d.error)

    def test_work(self):
        self.d.pos=-1050
        self.post('work')
        self.assertEqual(self.d.work,10.5)
        self.assertEqual(self.d.span,-4000)
        self.post('work',mm=12)
        self.assertEqual(self.d.work,12)
        self.assertEqual(self.d.pos,-1050)
        with self.assertRaises(ValueError):
            self.post('work',mm=41)
        with self.assertRaises(ValueError):
            self.post('cut',start=10.5)
        self.post('clear')
        self.assertEqual(self.d.work,12)
        self.assertEqual(self.d.span,-4000)
        self.assertIsNone(self.d.pos)
        self.post('zero')
        self.assertEqual(self.d.work,12)

    def test_profile_restart(self):
        path=w.LIB/'axis'
        self.d=w.Deck(MockIO(),path,'boot1')
        self.post('zero')
        self.d.pos=-12000
        self.post('limit',mm=150)
        self.post('work',mm=55.25)
        self.d=w.Deck(MockIO(),path,'boot1')
        self.assertEqual((self.d.span,self.d.mm,self.d.pos,self.d.work),(-12000,150,-12000,55.25))
        self.d=w.Deck(MockIO(),path,'boot2')
        self.assertEqual(self.d.last_pos,-12000)
        self.assertIsNone(self.d.pos)
        for op in ('home','goto','cut','work'):
            with self.assertRaises(ValueError):
                self.post(op)
        self.assertEqual(self.d.hw.log,[])
        self.post('locate',mm=55.25)
        self.assertEqual(self.d.pos,-4420)
        self.assertEqual(self.d.hw.log,[])
        self.post('jog',delta=-5,rate=100)
        self.idle()
        self.d=w.Deck(MockIO(),path,'boot2')
        self.assertEqual(self.d.pos,-4425)
        self.assertEqual(self.d.work,55.25)

    def test_interrupted_axis(self):
        path=w.LIB/'axis'
        self.d.axis_file=path
        self.d.boot='boot1'
        self.d.save_axis()
        self.post('jog',delta=1000)
        time.sleep(.08)
        interrupted=w.Deck(MockIO(),path,'boot1')
        self.assertIsNone(interrupted.pos)
        self.assertEqual(interrupted.work,2)
        self.post('stop')
        self.idle()
        self.d=w.Deck(MockIO(),path,'boot1')
        self.assertIsNone(self.d.pos)
        self.assertEqual(self.d.span,-4000)
        self.post('zero')
        self.assertEqual(self.d.pos,0)
        self.assertEqual(self.d.work,2)
        self.post('measure')
        self.d.pos=-6000
        self.post('limit',mm=60)
        self.assertEqual(self.d.work,2)
        self.assertFalse(self.d.measuring)

    def test_profile_save_error(self):
        self.d.axis_file=w.LIB/'missing'/'axis'
        with self.assertRaises(ValueError):
            self.post('work',mm=10)
        self.assertEqual(self.d.work,2)
        with self.assertRaises(ValueError):
            self.post('jog',delta=25)
        self.assertEqual(self.d.hw.log,[])

    def test_hold(self):
        h=self.post('hold',dir=1)
        time.sleep(.05)
        self.assertEqual(self.d.pos,-4000)
        self.post('renew',**h)
        time.sleep(.1)
        self.post('release',**h)
        self.assertFalse(self.post('renew',**h)['active'])
        self.idle()
        self.assertGreater(self.d.pos,-4000)
        self.assertEqual(self.d.span,-4000)
        self.assertEqual(self.d.pos,-4000+sum(v for k,v in self.d.hw.log if k=='axis'))

    def test_timeout_and_limit(self):
        h=self.post('hold',dir=1)
        self.post('renew',**h)
        self.idle()
        self.assertTrue(-4000<self.d.pos<=-3972)
        self.d.pos=-3
        new=self.post('hold',dir=1)
        self.assertFalse(self.post('renew',**h)['active'])
        self.post('renew',**new)
        self.idle()
        self.assertEqual(self.d.pos,0)
        with self.assertRaises(ValueError):
            self.post('hold',dir=1)

    def test_maintain(self):
        d=self.d
        with patch.object(d,'play'),patch.object(d,'move'),patch.object(d,'wait',side_effect=lambda dt: d.cancel.set() if dt==.15 else None):
            d.last_view=w.CLOCK()
            orig=d.wait
            def wait(dt):
                if dt==.15:
                    self.assertEqual(d.output,70)
                    self.assertEqual(d.tone,1350)
                    self.assertEqual(d.phase,'녹음 완료 · 회전 유지')
                    raise w.Cancel()
            d.wait=wait
            d.worker('cut',dict(self.j,keep=True),(dict(first=0,steps=1,sample=False,fade=False,seconds=4.6),[]))
            self.assertEqual(d.output,0)
            self.assertFalse(d.error,d.error)

    def test_sample(self):
        j=dict(self.j,start=55.25,end=150,sample=True)
        tracks=[dict(file='a',frames=w.HZ*237)]
        p,items=w.plan(j,tracks,-12000,150)
        self.assertTrue(p['fade'])
        self.assertEqual(items,[(None,86400),('a',30*w.HZ),(None,86400)])
        self.assertAlmostEqual(p['seconds'],33.6)
        self.assertEqual(p['steps'],224)
        self.assertAlmostEqual(p['actualEnd'],58.05)
        full,items=w.plan(dict(j,sample=False),tracks,-12000,150)
        self.assertFalse(full['fade'])
        self.assertAlmostEqual(full['program'],237)
        first=dict(file='b',frames=8*w.HZ)
        short,items=w.plan(j,[first],-12000,150)
        self.assertAlmostEqual(short['program'],8)
        two,items=w.plan(j,[first]+tracks,-12000,150)
        self.assertEqual(items[3],('a',19*w.HZ))
        self.assertEqual(w.fade_tail(bytes([5]*9600))[-4:],bytes(4))

    def test_alsa_status(self):
        sub=w.LIB/'sub0'
        sub.mkdir()
        status=sub/'status'
        status.write_text('state: RUNNING\nowner_pid   : 13471\n-----\nhw_ptr      : 9146\n')
        self.assertEqual(w.playback_position(13471,w.LIB),9146)
        self.assertIsNone(w.playback_position(123,w.LIB))
        status.write_text('closed\n')
        self.assertIsNone(w.playback_position(13471,w.LIB))

    def test_spindle_audio_only(self):
        self.d.pos=None
        with self.assertRaises(ValueError):
            self.post('soundcheck')
        with patch.object(self.d,'play') as play, patch.object(self.d,'wait'):
            self.post('soundcheck',raised=True,duty=76)
            self.idle()
            play.assert_called_once_with([(None,86400),(w.LIB/'song.pcm',48000),(None,86400)],fade=True)
        self.assertIn(('power',76),self.d.hw.log)
        self.assertEqual(self.d.output,0)
        self.assertTrue(all(k=='power' for k,_ in self.d.hw.log))
        self.assertIsNone(self.d.pos)


if __name__=='__main__':
    unittest.main()
