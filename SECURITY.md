# Security

Bellpull runs on `pull_request_target`, with a token that can write to issues and pull requests, on input that anyone can send. So please report privately anything that lets someone without write access:

- run code in its workflow, or read its token
- use a command, or get around a check, that's meant for maintainers
- make it act on another repository, issue, or pull request

[Report it here](https://github.com/Void1-1/bellpull/security/advisories/new) instead of in an issue. Only the latest release gets fixes.

A pull request that a rule should have caught isn't a vulnerability, as the rules only point out what a maintainer should look at. An issue is the right place for those.
