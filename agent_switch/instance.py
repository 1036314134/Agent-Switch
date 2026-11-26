"""One running application per data directory, without persistent system changes."""
import os


class InstanceGuard:
    def __init__(self, root):
        self.path = root / '.instance.lock'
        self.stream = None

    def acquire(self):
        stream = open(self.path, 'a+b')
        try:
            stream.seek(0, 2)
            if stream.tell() == 0:
                stream.write(b'0')
                stream.flush()
            stream.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            raise ValueError('Another Agent Switch instance is using this data directory.') from None
        self.stream = stream

    def close(self):
        if self.stream:
            self.stream.close()
            self.stream = None
