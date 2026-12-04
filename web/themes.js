(() => {
  const themes = ['gallery', 'blueprint', 'downhill', 'woodcut', 'radio'];
  const key = 'linkroom.theme';
  const root = document.documentElement;

  function apply(value) {
    root.dataset.theme = themes.includes(value) ? value : 'gallery';
  }

  // Enable native card resizing only between authentication documents.
  // Normal links and browser history still handle navigation.
  if (['/', '/login', '/register'].includes(location.pathname) &&
      window.CSS?.supports('view-transition-name: auth-card') &&
      !matchMedia('(prefers-reduced-motion: reduce)').matches) {
    const navigationStyle = document.createElement('style');
    navigationStyle.textContent = '@view-transition { navigation: auto; }';
    document.head.append(navigationStyle);
    window.addEventListener('pageswap', event => {
      if (!event.viewTransition) return;
      const destination = event.activation?.entry?.url;
      if (!destination || !['/login', '/register'].includes(new URL(destination).pathname) ||
          document.getElementById('login')?.classList.contains('hidden') ||
          matchMedia('(prefers-reduced-motion: reduce)').matches) {
        event.viewTransition.skipTransition();
      }
    });
  }

  let saved;
  try { saved = localStorage.getItem(key); } catch { /* Storage can be disabled. */ }
  apply(saved);

  document.addEventListener('DOMContentLoaded', () => {
    const dialog = document.getElementById('theme-dialog');
    const options = dialog.querySelector('.theme-options');
    function sync() {
      const theme = root.dataset.theme;
      for (const option of options.children) {
        option.setAttribute('aria-pressed', String(option.dataset.theme === root.dataset.theme));
      }
    }

    for (const [index, value] of themes.entries()) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'theme-option';
      button.dataset.theme = value;
      button.style.setProperty('--preview-row', (index * 25) + '%');
      button.setAttribute('aria-label', '选择第 ' + (index + 1) + ' 款界面');
      const thumbnail = document.createElement('span');
      thumbnail.className = 'theme-thumbnail';
      thumbnail.setAttribute('aria-hidden', 'true');
      button.append(thumbnail);
      button.addEventListener('click', () => {
        apply(value);
        try { localStorage.setItem(key, value); } catch { /* Use this tab's selection. */ }
        sync();
        dialog.close();
      });
      options.append(button);
    }
    function previewPage(page) {
      options.dataset.page = page;
      for (const tab of dialog.querySelectorAll('[data-preview-page]')) {
        tab.setAttribute('aria-pressed', String(tab.dataset.previewPage === page));
      }
    }
    for (const tab of dialog.querySelectorAll('[data-preview-page]')) {
      tab.addEventListener('click', () => previewPage(tab.dataset.previewPage));
    }
    sync();
    for (const trigger of document.querySelectorAll('[data-open-theme]')) {
      trigger.addEventListener('click', () => {
        previewPage(document.getElementById('app').classList.contains('hidden') ? 'login' : 'inbox');
        dialog.showModal();
        options.querySelector('[aria-pressed="true"]').focus();
      });
    }
    window.addEventListener('storage', event => {
      if (event.key === key || event.key === null) {
        apply(event.newValue);
        sync();
      }
    });
  });
})();
