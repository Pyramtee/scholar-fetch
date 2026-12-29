# Campus authentication

ScholarTool provides the network channel; campus portal authentication is a separate layer. `scholar-fetch` is not tied to one university. Every campus can use the default `manual` provider, and selected schools may also provide an automatic login provider.

## Manual authentication

Manual authentication is the default and does not require a school-specific plugin:

```bash
scholar-fetch campus list
scholar-fetch campus use manual
scholar-fetch auth login --portal-url https://your-campus.example.edu.cn
```

Replace the example URL with your campus authentication portal.

The flow is:

1. Activate ScholarTool.
2. Check TLS on the download channel.
3. If authentication is required, open or print the portal URL.
4. Complete authentication in a normal browser.
5. Poll the channel and continue when access is restored.

The manual provider does not read, save, or submit campus passwords. CAPTCHA, MFA, QR-code, and other interactive verification remain under the user's control. An unknown school can use manual authentication as long as the correct portal URL is supplied.

### Check whether login is needed

```bash
scholar-fetch status --json
```

Possible states include:

- `ready`: the channel is available;
- `login_required`: campus authentication is required;
- `unsupported`: the selected provider does not recognize the authentication entry point;
- `failed`: authentication or the channel check failed.

If the channel is already `ready`, skip `auth login` and run the download command directly.

### Detect a portal without credentials

```bash
scholar-fetch campus detect --json
```

The probe makes a credential-free HTTPS request inside the download sandbox. It
returns only a sanitized final URL, host list, redirect chain, HTTP status, and a
provider recommendation. It never reads response bodies, sends cookies, or
returns query strings. Same-host redirects are followed for at most three hops.
For a cross-host redirect, the sandbox returns the sanitized target with
`redirect_not_followed: true` instead of attempting arbitrary DNS resolution or
expanding its firewall.

If TLS interception indicates that authentication is required, the result
contains `auth_required: true` and exits with status 3. Authenticate first, then
retry. To explicitly allow the configured provider during detection, use
`scholar-fetch campus detect --allow-login`; the default remains `--no-login`.
Certificate verification is never disabled to follow a portal redirect.

### Download login behavior

Downloads use `--no-login` by default. If campus authentication is required, either run `scholar-fetch auth login` first or explicitly add `--allow-login` to the download command:

```bash
scholar-fetch hf download ylecun/mnist --repo-type dataset \
  --include 'mnist/*.parquet' --dry-run --allow-login
```

`--allow-login` invokes the configured provider only when authentication is needed. It does not make credentials available to the download sandbox.

## Configure the manual portal

The portal URL can be supplied on the command line or in `site.json`:

```json
{
  "campus_provider": "manual",
  "campus": {
    "portal_url": "https://your-campus.example.edu.cn",
    "timeout": 300
  }
}
```

The command-line `--portal-url` overrides the configured URL for that invocation. The timeout is in seconds; the manual provider waits for the browser login to complete and then rechecks the channel.

See [Installation](INSTALL_EN.md) for the configuration search order and default config location.

## Automatic authentication

Automatic login is an optional, school-specific provider. It must be selected explicitly:

```bash
python -m pip install -e '.[auth]'
scholar-fetch campus list
scholar-fetch campus use fudan
scholar-fetch auth setup
scholar-fetch auth login --provider fudan
scholar-fetch auth logout
```

If pipx was used for installation, include the `auth` extra in the pipx install command shown in [Installation](INSTALL_EN.md).

The `auto` credential backend prefers Python keyring and then `secret-tool`. It fails closed when neither secure backend is available and never silently falls back to a plaintext file. Set `credential_store` to `auto`, `keyring`, `secret-tool`, `file`, or `none` at the top level or under `campus` to persist the choice. The legacy file backend stores plaintext and is not recommended.

Never pass passwords through command-line arguments, environment variables, logs, or issue reports. `auth setup` uses hidden input and stores credentials through the selected backend. `auth logout` removes the stored entry.

Check whether the selected secure backend is available before starting an
interactive setup:

```bash
scholar-fetch auth setup --check --json
scholar-fetch auth setup --backend secret-tool
scholar-fetch auth login --backend secret-tool
```

The check does not read stored credentials. It exits with status 3 when the
backend is unavailable and prints installation guidance instead of prompting for
an account or password. A `--backend` override applies to that invocation. To
make it the default, persist `credential_store: "secret-tool"` in `site.json`.
JSON mode never prompts for credentials.

Automatic providers must:

- be explicitly enabled by the user;
- verify the authentication endpoint before submitting anything;
- run the browser in an isolated process group and network namespace;
- allow only the school's authentication IP;
- submit credentials at most once;
- stop and fall back to manual authentication for CAPTCHA, MFA, QR-code flows, or unexpected page changes;
- avoid logging browser protocol data, page text, URLs, cookies, or credentials.

## Status and diagnostics

```bash
scholar-fetch auth status --json
scholar-fetch auth inspect --json
scholar-fetch doctor --service auth --json
```

`auth status` and `auth inspect` do not read stored credentials. `doctor --service auth` checks provider dependencies and credential-backend availability, not whether a valid password has been saved.

For TLS or sandbox failures, run:

```bash
scholar-fetch --debug doctor --service hf --json
```

Then consult [Debugging](DEBUG.md). Do not paste credentials, cookies, page content, or signed URLs into logs or support requests.

## Adding another school

Implement a campus provider rather than modifying the ScholarTool, HF, or GCS core. Start with [Adding a campus provider](PROVIDERS.md). External providers can be registered through the `scholar_fetch.providers` entry point described in [Provider plugins](PROVIDER_PLUGINS.md).

Campus-provider plugins are trusted Python code. They do not expand the supported download-source domain list; see [Supported sources](SUPPORTED_SOURCES.md).

## Related documentation

- [Credential management](CREDENTIALS.md)
- [Threat model](THREAT_MODEL.md)
- [Installation](INSTALL_EN.md)
- [Quickstart](QUICKSTART_EN.md)
