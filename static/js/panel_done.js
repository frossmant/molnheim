window.frameElement?.dispatchEvent(new CustomEvent("panel-saved", {detail: {goto: document.currentScript.dataset.goto}}));
