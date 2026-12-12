"""DreamCompiler: profile-guided specialisation for a toy Python subset.

Research example, interpreter-bound, not a production JIT.  See
``CONTRACT.md`` for the binding design contract.
"""

from .core import DreamFunction, compile_function

__all__ = ["DreamFunction", "compile_function"]
