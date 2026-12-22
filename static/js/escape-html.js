/*
 * Text into HTML, the one way this app does it. The quotes count as much as
 * the angle brackets: the result also goes inside attributes, and a file name
 * on a remote host may hold any character. null and undefined become ''.
 */
window.escapeHtml = text => String(text ?? '')
    .replace(/[&<>"']/g, character => `&#${character.charCodeAt(0)};`);
