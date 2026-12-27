"use strict";

(function () {
  var STORAGE_KEY = "moex_agent_dash_api_key";
  var LINK_FLAG_KEY = "moex_agent_dash_key_from_link";

  function consumeEarlyFragmentKey() {
    var rawHash = window.location.hash || "";
    if (rawHash.indexOf("#key=") !== 0) {
      return false;
    }
    var parsed = "";
    try {
      parsed = decodeURIComponent(rawHash.slice(5).split("&")[0]);
    } catch (decodeErr) {
      parsed = "";
    }
    try {
      window.history.replaceState(null, "", window.location.pathname + window.location.search);
    } catch (historyErr) {
      // Fragment stays client-side only and is never sent in HTTP requests.
    }
    if (!parsed) {
      return false;
    }
    try {
      window.sessionStorage.setItem(STORAGE_KEY, parsed);
      window.sessionStorage.setItem(LINK_FLAG_KEY, "1");
    } catch (storageErr) {
      return false;
    }
    return true;
  }

  consumeEarlyFragmentKey();
})();
