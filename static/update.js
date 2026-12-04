(() => {
  const SLOW_POLL_MS = 30000;
  const FAST_POLL_MS = 1000;
  let timer = null;
  let ui = null;
  let dismissedVersion = null;

  const api = async (path, method = 'GET', body) => {
    const response = await fetch(path, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
    return data;
  };

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  const notify = (message, type = 'warning') => {
    if (window.showNotification) window.showNotification(message, type);
  };

  const formatSize = (bytes) => (bytes ? `${(bytes / 1048576).toFixed(1)} MB` : '');

  function build() {
    const workspace = document.querySelector('.workspace');
    const sidebar = document.querySelector('.sidebar');
    if (!workspace) return null;

    const banner = el('section', 'update-banner');
    banner.hidden = true;
    banner.setAttribute('role', 'status');
    const text = el('div', 'update-text');
    const title = el('strong');
    const detail = el('span', 'update-detail');
    text.append(title, detail);
    const track = el('div', 'update-progress');
    const bar = el('div');
    track.append(bar);
    const action = el('button', 'button primary', 'Download');
    action.type = 'button';
    const later = el('button', 'button text', 'Later');
    later.type = 'button';
    banner.append(text, track, action, later);
    const topbar = workspace.querySelector('.topbar');
    workspace.insertBefore(banner, topbar ? topbar.nextSibling : workspace.firstChild);

    const panel = el('div', 'sidebar-updates');
    panel.hidden = true;
    const heading = el('p', 'sidebar-updates-title', 'Software updates');
    const status = el('p', 'sidebar-updates-status');
    const check = el('button', 'button secondary', 'Check for updates');
    check.type = 'button';
    const autoLabel = el('label', 'sidebar-updates-auto');
    const auto = document.createElement('input');
    auto.type = 'checkbox';
    autoLabel.append(auto, document.createTextNode(' Check automatically'));
    panel.append(heading, status, check, autoLabel);
    if (sidebar) sidebar.append(panel);

    return { banner, title, detail, track, bar, action, later, panel, status, check, auto };
  }

  function render(state) {
    const visible = state.configured && state.supported;
    ui.panel.hidden = !visible;
    if (!visible) {
      ui.banner.hidden = true;
      return;
    }
    ui.auto.checked = state.auto_check;
    ui.status.textContent = `Version ${state.current_version}`;

    const latest = state.latest;
    const showBanner = latest && ['available', 'downloading', 'ready', 'error', 'installing'].includes(state.state)
      && !(state.state === 'available' && dismissedVersion === latest.version && !latest.mandatory);
    ui.banner.hidden = !showBanner;
    if (!showBanner) return;

    const required = latest.mandatory ? ' (required)' : '';
    ui.banner.classList.toggle('error', state.state === 'error');
    ui.track.hidden = state.state !== 'downloading';
    ui.bar.style.width = `${state.progress || 0}%`;
    ui.later.hidden = state.state !== 'available' || latest.mandatory;
    ui.action.hidden = state.state === 'downloading' || state.state === 'installing';
    ui.action.disabled = false;

    if (state.state === 'available') {
      ui.title.textContent = `Update available: v${latest.version}${required}`;
      ui.detail.textContent = [latest.notes, formatSize(latest.size)].filter(Boolean).join(' · ');
      ui.action.textContent = 'Download';
      ui.action.dataset.step = 'download';
    } else if (state.state === 'downloading') {
      ui.title.textContent = `Downloading v${latest.version}…`;
      ui.detail.textContent = `${state.progress || 0}%`;
    } else if (state.state === 'ready') {
      ui.title.textContent = `Update v${latest.version} is ready${required}`;
      ui.detail.textContent = state.message || 'The app will restart. Do not unplug the controller during an update.';
      ui.action.textContent = 'Install and restart';
      ui.action.dataset.step = 'install';
    } else if (state.state === 'installing') {
      ui.title.textContent = `Installing v${latest.version}…`;
      ui.detail.textContent = 'The app will close and reopen by itself.';
    } else {
      ui.title.textContent = 'Update failed';
      ui.detail.textContent = state.message || 'Something went wrong.';
      ui.action.textContent = 'Try again';
      ui.action.dataset.step = latest ? 'download' : 'check';
    }
  }

  let latestRequest = 0;

  async function refresh() {
    // Several refreshes can overlap (timer, button clicks). Only the newest one may
    // update the page, otherwise an older answer arriving late shows a stale state.
    const mine = ++latestRequest;
    let delay = SLOW_POLL_MS;
    try {
      const state = await api('/api/update/state');
      if (mine !== latestRequest) return;
      render(state);
      if (state.state === 'downloading') delay = FAST_POLL_MS;
    } catch (error) {
      // The local server is restarting or closing; stay quiet.
      if (mine !== latestRequest) return;
    }
    clearTimeout(timer);
    timer = setTimeout(refresh, delay);
  }

  async function run(button, task, busyLabel) {
    const original = button.textContent;
    button.disabled = true;
    if (busyLabel) button.textContent = busyLabel;
    try {
      await task();
    } catch (error) {
      notify(error.message);
    } finally {
      button.disabled = false;
      if (busyLabel) button.textContent = original;
      refresh();
    }
  }

  function start() {
    ui = build();
    if (!ui) return;

    ui.action.addEventListener('click', () => {
      const installing = ui.action.dataset.step === 'install';
      run(ui.action, async () => {
        await api(installing ? '/api/update/install' : '/api/update/download', 'POST');
        if (!installing) notify('Download started.', 'success');
      }, installing ? 'Starting installer…' : 'Starting…');
    });
    ui.later.addEventListener('click', async () => {
      const state = await api('/api/update/state');
      dismissedVersion = state.latest && state.latest.version;
      render(state);
    });
    ui.check.addEventListener('click', () => run(ui.check, async () => {
      const state = await api('/api/update/check', 'POST');
      dismissedVersion = null;
      if (state.latest && ['available', 'ready', 'downloading'].includes(state.state)) {
        notify(`Update v${state.latest.version} is available.`, 'success');
      } else if (state.check_error) notify(state.check_error);
      else if (state.state === 'up_to_date') notify('You have the latest version.', 'success');
      render(state);
    }));
    ui.auto.addEventListener('change', () => run(ui.auto, async () => {
      render(await api('/api/update/settings', 'POST', { auto_check: ui.auto.checked }));
    }));
    refresh();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
