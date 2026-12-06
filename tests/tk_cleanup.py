"""Tk interpreters must be finalized on the thread that created them."""
import gc


def release_tk_fixture(case, *attributes):
    # The test has destroyed all native windows. Drop the remaining Python
    # owners and collect widget cycles here, before a network worker starts.
    for name in attributes:
        case.__dict__.pop(name, None)
    gc.collect()
