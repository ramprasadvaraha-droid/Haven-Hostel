(() => {
  const passwordInputs = document.querySelectorAll('input[type="password"]');
  let generatedId = 0;

  function makeToggle(input, wrapper) {
    let button = wrapper.querySelector('.auth-password-toggle');
    if (!button) {
      button = document.createElement('button');
      button.className = 'auth-password-toggle';
      button.type = 'button';
      button.setAttribute('aria-label', 'Show password');
      button.setAttribute('aria-pressed', 'false');
      button.title = 'Show password';

      const svgNamespace = 'http://www.w3.org/2000/svg';
      const svg = document.createElementNS(svgNamespace, 'svg');
      svg.setAttribute('viewBox', '0 0 24 24');
      svg.setAttribute('aria-hidden', 'true');
      svg.setAttribute('focusable', 'false');

      const eye = document.createElementNS(svgNamespace, 'path');
      eye.setAttribute('d', 'M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7Z');
      const pupil = document.createElementNS(svgNamespace, 'circle');
      pupil.setAttribute('cx', '12');
      pupil.setAttribute('cy', '12');
      pupil.setAttribute('r', '3');
      const slash = document.createElementNS(svgNamespace, 'path');
      slash.classList.add('auth-password-slash');
      slash.setAttribute('d', 'm4 4 16 16');

      svg.append(eye, pupil, slash);
      button.append(svg);
      wrapper.append(button);
    }

    if (button.dataset.passwordVisibilityReady === 'true') return;
    button.dataset.passwordVisibilityReady = 'true';
    if (!input.id) {
      do {
        generatedId += 1;
        input.id = `password-field-${generatedId}`;
      } while (document.getElementById(input.id) !== input);
    }
    button.setAttribute('aria-controls', input.id);
    button.addEventListener('click', () => {
      const visible = input.type === 'password';
      input.type = visible ? 'text' : 'password';
      button.setAttribute('aria-pressed', String(visible));
      button.setAttribute('aria-label', visible ? 'Hide password' : 'Show password');
      button.title = visible ? 'Hide password' : 'Show password';
    });
  }

  for (const input of passwordInputs) {
    let wrapper = input.parentElement;
    if (!wrapper.classList.contains('auth-password-input')) {
      wrapper = document.createElement('span');
      wrapper.className = 'auth-password-input';
      input.parentNode.insertBefore(wrapper, input);
      wrapper.append(input);
    }
    makeToggle(input, wrapper);
  }
})();
