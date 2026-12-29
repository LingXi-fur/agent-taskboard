"""Keep command results intact when a downstream stdout reader exits early."""

import os
import sys


class _Output:
    def __init__(self, stream):
        self.stream = stream
        self.closed_pipe = False

    def __getattr__(self, attr):
        return getattr(self.stream, attr)

    def write(self, text):
        if not self.closed_pipe:
            try:
                return self.stream.write(text)
            except BrokenPipeError:
                self.closed_pipe = True
        return len(text)

    def flush(self):
        try:
            self.stream.flush()
        except BrokenPipeError:
            self.closed_pipe = True


def deliver(command, argv):
    # Catch only stdout delivery failures. Even an immediate write failure
    # must let the command finish computing its actual exit code.
    output = _Output(sys.stdout)
    sys.stdout = output
    try:
        return command(argv)
    finally:
        sys.stdout = output.stream
        output.flush()
        if output.closed_pipe and output.stream is sys.__stdout__:
            # Avoid another failed flush (exit 120) during Python shutdown.
            try:
                with open(os.devnull, "w", encoding="utf-8") as sink:
                    os.dup2(sink.fileno(), output.stream.fileno())
            except OSError:
                # A closed descriptor or unavailable devnull must not replace
                # the command's exception or result.
                sys.stdout = None
