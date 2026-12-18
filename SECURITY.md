# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| 5.6.x | Yes |
| < 5.6 | Please upgrade to the latest release |

## Verifying Official Downloads

Official installers and Android APKs are distributed exclusively through [GitHub Releases](https://github.com/Praginii/BhavyaUSBIP/releases) and verified by SHA-256 checksums:

- **Windows v5.6.2 (`BhavyaUSBIP_Setup_v5.6.2.exe`):**
  `26e2fa5fa8d25a005acd30af1de3a1654e0c9f4e0f42e663ac0f2a03d2fe8229`
- **Android USB Host Server v1.1.3 (`BhavyaUSBIP-Android-1.1.3.apk`):**
  `d9064c982e4a6b33806d4cd4bfb4f71f5ec898a07dfe2cfe80f3c90c14a2c14b`
- **Windows v5.6.1 (`BhavyaUSBIP_Setup_v5.6.1.exe`):**
  `0a0a9700b8383ffd986e95cb8f3fc1cd2d14c73ec32cc072ba2f029709730445`
- **Android USB Host Server v1.1.2 (`BhavyaUSBIP-Android-1.1.2.apk`):**
  `f8cb530f5c4f477997a2f031cdd1f3e3585e2d0044b7cbe7bf9bf14ffe53b41d`
- **Windows v5.6.0 (`BhavyaUSBIP_Setup_v5.6.0.exe`):**
  `e0eb6a02d545d36656fdd4f2c0bbab66036c91ea31c8e964f2672524709e85e5`

You can verify a downloaded installer in PowerShell:

```powershell
Get-FileHash -Algorithm SHA256 .\BhavyaUSBIP_Setup_v5.6.2.exe
```

## Reporting a Vulnerability

If you discover a security vulnerability, credential exposure, or driver/transport issue in BhavyaUSBIP:

1. **Do not** post secrets, Firebase Admin SDK keys, tokens, or private tunnel URLs in public issues.
2. Open a private vulnerability report via GitHub Security Advisories (if enabled) or contact the repository maintainer directly.
3. For non-sensitive driver or app bugs, please use the [Bug Report template](https://github.com/Praginii/BhavyaUSBIP/issues/new/choose).
