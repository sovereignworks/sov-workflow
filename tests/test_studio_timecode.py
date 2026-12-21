import math
import subprocess
import sys
import unittest

from studio_timecode import locate

SAMPLE = """tick,t,x,north,height,depth,centre_hit,nearest
0,0,2,4,3,6,Roof,2
1,0.041666666666666664,3,5,3,5,"Cart, blue",2
2,0.08333333333333333,4,6,3,4,Gate,2
"""
INVALID_NUMBERS = (True, False, None, "1", math.nan, math.inf, -math.inf)


class LocateTests(unittest.TestCase):
    def test_sample(self):
        expected = {
            "tick": "1",
            "t": "0.041666666666666664",
            "x": "3",
            "north": "5",
            "height": "3",
            "depth": "5",
            "centre_hit": "Cart, blue",
            "nearest": "2",
        }
        self.assertEqual(locate(SAMPLE, 0.05, 24, (100, 200), 2), (expected, (106, 190), "#tick=1"))

    def test_frame_boundaries(self):
        for seconds, tick in (
            (0, 0),
            (math.nextafter(1 / 24, 0), 0),
            (1 / 24, 1),
            (2 / 24, 2),
            (3 / 24, 2),
        ):
            with self.subTest(seconds=seconds):
                row, _, anchor = locate(SAMPLE, seconds, 24, (0, 0), 1)
                self.assertEqual((row["tick"], anchor), (str(tick), f"#tick={tick}"))
        self.assertEqual(locate(SAMPLE, math.nextafter(3 / 13, 0), 13, (0, 0), 1)[2], "#tick=2")

    def test_finite_scales_and_sequence_origin(self):
        self.assertEqual(locate(SAMPLE, 0, 24, [1.5, 2], -0.5)[1], (0.5, 4))
        self.assertEqual(locate(SAMPLE, 0, 24, [1.5, 2], 0)[1], (1.5, 2))

    def test_boundary_rounding(self):
        source = "tick,x,north\n" + "".join(f"{i},0,0\n" for i in range(31))
        for fps, index in ((24, 5), (25, 29)):
            with self.subTest(fps=fps):
                time = index / fps
                prior = math.nextafter(time, 0)
                self.assertEqual(locate(source, prior, fps, (0, 0), 1)[2], f"#tick={index - 1}")
                self.assertEqual(locate(source, time, fps, (0, 0), 1)[2], f"#tick={index}")

    def test_invalid_arguments(self):
        invalid = {
            "seconds": (*INVALID_NUMBERS, -0.01, math.nextafter(3 / 24, math.inf), 1),
            "fps": (*INVALID_NUMBERS, 0, -1, 24.0),
            "origin": (
                None,
                1,
                (),
                (1,),
                (1, 2, 3),
                "12",
                {0: 1, 1: 2},
                b"12",
                *((v, 0) for v in INVALID_NUMBERS),
                *((0, v) for v in INVALID_NUMBERS),
            ),
            "scale": INVALID_NUMBERS,
        }
        defaults = dict(seconds=0, fps=24, origin=(0, 0), scale=1)
        for name, values in invalid.items():
            for value in values:
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    locate(SAMPLE, **(defaults | {name: value}))

    def test_invalid_csv(self):
        for data in (
            None,
            b"tick,x,north\n0,1,2",
            "",
            "\n",
            "tick,x,north\n",
            "x,north\n1,2",
            "tick,north\n0,2",
            "tick,x\n0,1",
            "tick,x,x,north\n0,1,2,3",
            "tick,x,north,extra\n0,1,2",
            "tick,x,north\n0,1,2,3",
            'tick,x,north,extra\n0,1,2,"unfinished',
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                locate(data, 0, 24, (0, 0), 1)

    def test_invalid_ticks_across_entire_cut(self):
        for ticks in (
            ("1",),
            ("0", ""),
            ("0", "-1"),
            ("0", "1.0"),
            ("0", "a"),
            ("0", "0"),
            ("0", "2"),
            ("0", "2", "1"),
            ("0", "1", "1"),
        ):
            data = "tick,x,north\n" + "".join(f"{tick},1,2\n" for tick in ticks)
            with self.subTest(ticks=ticks), self.assertRaises(ValueError):
                locate(data, 0, 24, (0, 0), 1)

    def test_invalid_coordinates_on_unselected_frame(self):
        for value in ("", "bad", "NaN", "Inf", "-Inf", "1e999"):
            for x, north in ((value, "2"), ("1", value)):
                with self.subTest(x=x, north=north), self.assertRaises(ValueError):
                    locate(f"tick,x,north\n0,1,2\n1,{x},{north}", 0, 24, (0, 0), 1)

    def test_offline_lookup(self):
        # Audit hooks are permanent, so isolate the hook in a child interpreter.
        script = """
import sys
from studio_timecode import locate

def audit(event, args):
    if event == "open" or event.startswith(("socket.", "subprocess.", "os.")):
        raise AssertionError(event)

sys.addaudithook(audit)
print(locate(sys.argv[1], 0.05, 24, (100, 200), 2)[2])
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, SAMPLE], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "#tick=1\n")
