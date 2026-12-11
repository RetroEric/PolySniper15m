const oneYearInSeconds = 365 * 24 * 60 * 60;

function cookieName(id: string) {
  return `roundline-checkbox-${encodeURIComponent(id)}`;
}

export function readCheckbox(id: string): boolean | undefined {
  try {
    const prefix = `${cookieName(id)}=`;
    const value = document.cookie.split(';').map(cookie => cookie.trim())
      .find(cookie => cookie.startsWith(prefix))?.slice(prefix.length);
    if (value === '1') return true;
    if (value === '0') return false;
  } catch {
    // Cookie access can be blocked by browser settings.
  }
}

export function saveCheckbox(id: string, checked: boolean | undefined) {
  try {
    const secure = location.protocol === 'https:' ? '; Secure' : '';
    const age = checked === undefined ? 0 : oneYearInSeconds;
    document.cookie = `${cookieName(id)}=${checked ? '1' : '0'}; Max-Age=${age}; Path=/; SameSite=Strict${secure}`;
  } catch {
    // The checkbox still works when cookies are unavailable.
  }
}

export function rememberCheckbox(control: HTMLInputElement, fallback = control.defaultChecked) {
  control.checked = readCheckbox(control.id) ?? fallback;
  control.addEventListener('change', () => saveCheckbox(control.id, control.checked));
}
