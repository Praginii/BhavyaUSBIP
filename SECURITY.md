# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| 5.6.x | Yes |
| < 5.6 | Please upgrade to the latest release |

## Verifying Official Downloads

Official Windows installers are distributed exclusively through [GitHub Releases](https://github.com/Praginii/BhavyaUSBIP/releases) and verified by SHA-256 checksums:

- **v5.6.0 (`BhavyaUSBIP_Setup_v5.6.0.exe`):**
  `e0eb6a02d545d36656fdd4f2c0bbab66036c91ea31c8e964f2672524709e85e5`

You can verify a downloaded installer in PowerShell:

```powershell
Get-FileHash -Algorithm SHA256 .\BhavyaUSBIP_Setup_v5.6.0.exe
```

## Reporting a Vulnerability

If you discover a security vulnerability, credential exposure, or driver/transport issue in BhavyaUSBIP:

1. **Do not** post secrets, Firebase Admin SDK keys, tokens, or private tunnel URLs in public issues.
2. Open a private vulnerability report via GitHub Security Advisories (if enabled) or contact the repository maintainer directly.
3. For non-sensitive driver or app bugs, please use the [Bug Report template](https://github.com/Praginii/BhavyaUSBIP/issues/new/choose).
