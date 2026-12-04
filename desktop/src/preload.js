'use strict';
// The one thing the page learns about the shell, and the one thing the shell learns
// from the page. Nothing is exposed to the page's scripts.
const { ipcRenderer } = require('electron');

window.addEventListener('DOMContentLoaded', () => {
  // The Command Center leaves room for the window's controls and drags by its title bar.
  document.documentElement.setAttribute('data-shell', 'desktop');
  // Its sidebar's sections, in order, for the Go menu and Command-1 to Command-9.
  const links = document.querySelectorAll('.cc-nav a[data-nav]');
  const sections = Array.prototype.map.call(links, (a) => {
    const label = a.querySelector('.cc-nav__label');
    return { label: (label ? label.textContent : a.textContent).trim(), path: a.getAttribute('href') };
  });
  if (sections.length) ipcRenderer.send('mm:sections', sections);
});
