"""tfx - a scriptable terminal file explorer with live feedback."""
from .core import VERSION as __version__
from .core import Aborted, CommandError, Explorer
from . import commands as _commands  # noqa: F401  (registers every explorer command)
from . import script as _script      # noqa: F401  (registers script-only commands)
from .script import Fx, Program, Runner, ScriptError, check_program, load_program, parse

__all__ = ["Explorer", "Runner", "Fx", "Program", "CommandError", "ScriptError", "Aborted",
           "parse", "load_program", "check_program", "__version__"]
