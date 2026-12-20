import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

/**
 * Preview mode: while true, every page carries <meta name="robots" content="noindex">.
 * FLIP THIS TO false AT THE 2.0.0 LAUNCH.
 */
export const PREVIEW = true;

export const SITE_NAME = 'J-stack';
export const SITE_URL = 'https://j-stack.vercel.app';
export const GITHUB_URL = 'https://github.com/jensabrahamsson/jstack';
export const TITLE = 'J-stack – delegate multi-day work to coding agents';
export const DESCRIPTION =
  'J-stack is a set of agent skills and a Python CLI for delegating multi-day work to coding agents, with a read-only Cockpit dashboard. Not the JDK jstack tool.';
export const OG_IMAGE = '/media/og.png'; // 1200x630, rendered from scripts/og.html

// Fallback used only if the repo source is not reachable at build time.
// Keep in sync with CORE_VERSION in delivery-graph/jstack_cli.py.
const FALLBACK_VERSION = '2.0.0-rc4';

function readVersion(): string {
  try {
    const src = readFileSync(
      fileURLToPath(new URL('../../../delivery-graph/jstack_cli.py', import.meta.url)),
      'utf8',
    );
    return src.match(/^CORE_VERSION\s*=\s*["']([^"']+)["']/m)?.[1] ?? FALLBACK_VERSION;
  } catch {
    return FALLBACK_VERSION;
  }
}
export const VERSION = readVersion();

// Derived from VERSION so the label stays correct after the 2.0.0 launch:
// a hyphen in the semver string marks a prerelease (for example 2.0.0-rc5).
export const IS_PRERELEASE = VERSION.includes('-');
export const RELEASE_BASE_VERSION = VERSION.split('-')[0];
export const VERSION_LABEL = IS_PRERELEASE ? 'Release candidate' : 'Version';
