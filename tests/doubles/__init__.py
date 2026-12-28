"""Test doubles that the suites (`tests/suites/`) and the tools of `tests/eval/` share.

- `replykit`: one reply through the real reply path, with a fake bot, a fake model and a store in memory.
- `fake_anthropic`: a fake `anthropic` SDK for the reply model.
- `hostile_media`: small files that take much memory in a decoder, and the memory that each child process took.
- `jev_http`: a false Jev at the HTTP client, which records each text that leaves.

Import them as `tests.doubles.<module>`, with the code root on `sys.path`. These modules are not suites.
"""
