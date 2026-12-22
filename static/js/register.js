/*
 * The register page's password-match indicator and submit guard: an empty
 * confirm field shows nothing and may be submitted (the browser asks for it),
 * a mismatch blocks submit and moves focus to the confirm field. Colours come
 * from the .hint-success / .hint-error theme tokens; the message goes in as
 * text, so a translation can never become markup.
 */
(function () {
    const SPRITE = document.querySelector('meta[name="icon-sprite"]').content;

    function setIndicator(indicator, symbol, message, stateClass) {
        indicator.textContent = '';
        indicator.className = 'a5-hint password-match-indicator'
            + (stateClass ? ' ' + stateClass : '');
        if (!symbol) {
            return;
        }
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        svg.setAttribute('class', 'a5-icon');
        svg.setAttribute('aria-hidden', 'true');
        const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
        use.setAttribute('href', SPRITE + '#' + symbol);
        svg.appendChild(use);
        indicator.appendChild(svg);
        indicator.appendChild(document.createTextNode(' ' + message));
    }

    function checkPasswordMatch() {
        const password = document.getElementById('password').value;
        const confirmPassword = document.getElementById('confirm_password').value;
        const indicator = document.getElementById('passwordMatchIndicator');

        if (confirmPassword.length === 0) {
            setIndicator(indicator, null, '', '');
            return true;
        }
        if (password === confirmPassword) {
            setIndicator(indicator, 'icon-circle-check',
                (window.i18n && i18n.t('auth.passwordsMatch')) || 'Passwords match',
                'hint-success match');
            return true;
        }
        setIndicator(indicator, 'icon-circle-alert',
            (window.i18n && i18n.t('auth.passwordsNoMatch')) || 'Passwords do not match',
            'hint-error no-match');
        return false;
    }

    document.getElementById('registerForm').addEventListener('submit', (e) => {
        if (!checkPasswordMatch()) {
            e.preventDefault();
            document.getElementById('confirm_password').focus();
        }
    });

    document.addEventListener('DOMContentLoaded', () => {
        document.getElementById('password')
            .addEventListener('input', checkPasswordMatch);
        document.getElementById('confirm_password')
            .addEventListener('input', checkPasswordMatch);
    });
})();
