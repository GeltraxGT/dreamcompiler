# DreamCompiler

Code that rewrites itself: a runtime profiler watches hot paths and
specialises functions — constant folding, branch pruning, type
specialisation, inline caches — behind correctness guards with deopt and
rollback when the profile lies.

Research example, toy subset, interpreter-bound. Not a production JIT.
See `CONTRACT.md` for the binding design contract; full README lands with
integration.
