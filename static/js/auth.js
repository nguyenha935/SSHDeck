(function() {
    'use strict';

    // A press on a touch screen shows each control's :active look: hover looks
    // are gated to (hover: hover), because a tap left them stuck on until the
    // next tap elsewhere. iOS Safari applies :active only while a touchstart
    // listener exists on the element or an ancestor; this one does nothing else.
    document.addEventListener('touchstart', () => {}, { passive: true });

    function setFieldState(input, hintEl, message, isValid) {
        if (!input || !hintEl) {
            return;
        }
        input.classList.toggle('is-valid', Boolean(isValid));
        input.classList.toggle('is-invalid', isValid === false);
        hintEl.textContent = message || '';
        hintEl.classList.toggle('hint-error', isValid === false);
        hintEl.classList.toggle('hint-success', isValid === true);
    }

    function setupPasswordToggles() {
        document.querySelectorAll('.password-toggle').forEach(button => {
            button.addEventListener('click', () => {
                const targetId = button.dataset.target;
                const input = document.getElementById(targetId);
                if (!input) {
                    return;
                }
                const isHidden = input.getAttribute('type') === 'password';
                input.setAttribute('type', isHidden ? 'text' : 'password');
                button.classList.toggle('active', isHidden);
            });
        });
    }

    function setupLoginValidation() {
        const username = document.getElementById('username');
        const password = document.getElementById('password');
        const usernameHint = document.getElementById('loginUsernameHint');
        const passwordHint = document.getElementById('loginPasswordHint');

        if (!username || !password) {
            return;
        }

        username.addEventListener('input', () => {
            const value = username.value.trim();
            setFieldState(username, usernameHint, i18n.t(value ? 'field.accountOk' : 'field.accountRequired'), Boolean(value));
        });

        password.addEventListener('input', () => {
            const value = password.value;
            setFieldState(password, passwordHint, i18n.t(value ? 'field.ready' : 'field.passwordRequired'), Boolean(value));
        });
    }

    function setupRegisterValidation() {
        const username = document.getElementById('username');
        const password = document.getElementById('password');
        const confirm = document.getElementById('confirm_password');
        const usernameHint = document.getElementById('registerUsernameHint');
        const passwordHint = document.getElementById('registerPasswordHint');
        const confirmHint = document.getElementById('registerConfirmHint');

        if (!username || !password || !confirm) {
            return;
        }

        username.addEventListener('input', () => {
            const value = username.value.trim();
            const isValid = /^[a-zA-Z0-9_]{3,32}$/.test(value);
            setFieldState(
                username,
                usernameHint,
                i18n.t(!value ? 'field.accountRequired' : (isValid ? 'field.userOk' : 'field.accountBad')),
                value ? isValid : false
            );
        });

        password.addEventListener('input', () => {
            const value = password.value;
            const isValid = value.length >= 8;
            setFieldState(password, passwordHint, i18n.t(isValid ? 'field.passwordOk' : 'auth.passwordHint'), isValid);
        });

        const checkMatch = () => {
            const match = confirm.value && confirm.value === password.value;
            setFieldState(confirm, confirmHint, match ? `✓ ${i18n.t('auth.passwordsMatch')}` : i18n.t('auth.passwordsNoMatch'), match);
        };

        confirm.addEventListener('input', checkMatch);
        password.addEventListener('input', checkMatch);
    }

    document.addEventListener('DOMContentLoaded', () => {
        setupPasswordToggles();
        setupLoginValidation();
        setupRegisterValidation();
    });
})();
