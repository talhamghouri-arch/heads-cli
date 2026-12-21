## Summary

What changed and why?

## Checks

- [ ] `python -m ruff check heads tests`
- [ ] `python -m compileall -q heads tests`
- [ ] `python -m coverage run -m unittest discover -s tests -v`
- [ ] `python -m coverage report`
- [ ] `python -m build` (when packaging changes)

## Safety

Does this change permissions, project trust, sandboxing, child processes, or
file writes? If yes, list the negative tests added.

## Notes

Anything not tested, known limits, or follow-up work.
