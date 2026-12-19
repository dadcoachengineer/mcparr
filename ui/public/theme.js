// Applies the theme kept in this browser before the page is first drawn, so a light theme does not
// show dark for a moment while the interface loads (#17). The interface applies it again, and
// follows a change of the system's theme. A classic script from the page's own origin, as the
// content security policy allows; blocked storage leaves the default, dark.
(function () {
  var theme = null;
  try {
    theme = window.localStorage.getItem("mcparr.theme");
  } catch (blocked) {
    return;
  }
  if (theme === "system") {
    theme = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  if (theme === "light") {
    document.documentElement.setAttribute("data-theme", "light");
  }
})();
