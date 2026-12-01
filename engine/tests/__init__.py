import os


def symlink_or_skip(case, src, dst):
    """Create a symlink, or skip when the OS refuses (Windows without Developer Mode).

    These tests guard security promises, so CI sets LACK_REQUIRE_SYMLINKS=1 to turn
    the skip into a failure instead of letting it pass silently.
    """
    try:
        os.symlink(src, dst)
    except (OSError, NotImplementedError) as e:
        if os.environ.get("LACK_REQUIRE_SYMLINKS") == "1":
            case.fail("symlinks required but unavailable: %s" % e)
        case.skipTest("symlinks unavailable")
