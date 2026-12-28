# Security policy

Please report vulnerabilities privately with **Report a vulnerability** on the
[Security tab](https://github.com/hsirigar/toolparity/security) of this repository, not in a public issue.

These count as vulnerabilities:

- a credential from the configuration that appears in a report, a recording, or the terminal
- a check that passes although an interface broke the contract
- `record` or `replay` calling a tool that is not marked `read_only: true`
- a response from the application under test that runs code in the HTML report

[`demo/broken.py`](demo/broken.py) is vulnerable on purpose. Only the latest version receives fixes.
