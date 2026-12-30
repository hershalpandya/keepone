# Security Policy

## Supported Versions

Security fixes are applied to the latest release on `main`.

| Version | Supported |
| ------- | --------- |
| `0.2.x` / `main` | :white_check_mark: |
| `< 0.2.0` | :x: |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report vulnerabilities privately using **GitHub Private Vulnerability Reporting** on this repository:

1. Go to the **Security** tab of `hershalpandya/keepone`.
2. Select **Advisories** → **Report a vulnerability**.
3. Include a description of the issue, reproduction steps (using synthetic/throwaway data — never real personal files or credentials), and potential impact.

You can expect an acknowledgement within 7 days. Once confirmed, a fix will be developed privately and coordinated before public disclosure.

## Scope Notes

KeepOne operates on local filesystems and external `rclone` remotes. Reports involving unintended file deletion/overwrite, path traversal or symlink escape, command injection into `rclone` subprocesses, or unintended exposure of catalog/plan metadata are in scope.
