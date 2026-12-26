/* VaultPlay v0.2.6 drop reader: recursively extract media files (and their
 * top-level folder name) from a DragEvent.dataTransfer, like a desktop file
 * manager. Entries must be snapshotted synchronously inside the drop handler,
 * because the browser clears dataTransfer.items once the handler returns. */
(function () {
  "use strict";

  var MAX_DEPTH = 10;
  var MAX_SCANNED_ENTRIES = 2000;
  var IGNORED_NAMES = { "thumbs.db": true, "desktop.ini": true };

  /** Capture dropped entries now; the returned snapshot can be read later. */
  function snapshotDrop(dataTransfer) {
    var snapshot = { entries: [], files: [], usedEntries: false };
    if (!dataTransfer) return snapshot;
    var items = dataTransfer.items;
    if (items && items.length && typeof items[0].webkitGetAsEntry === "function") {
      for (var i = 0; i < items.length; i++) {
        var item = items[i];
        if (item.kind && item.kind !== "file") continue;
        var entry = null;
        try { entry = item.webkitGetAsEntry(); } catch (_e) { entry = null; }
        if (entry) {
          snapshot.entries.push(entry);
          snapshot.usedEntries = true;
        } else {
          var fallback = item.getAsFile ? item.getAsFile() : null;
          if (fallback) snapshot.files.push(fallback);
        }
      }
    }
    if (!snapshot.usedEntries) {
      snapshot.files = Array.prototype.slice.call(dataTransfer.files || []);
    }
    return snapshot;
  }

  function isHiddenName(name) {
    var n = String(name || "");
    return n.charAt(0) === "." || IGNORED_NAMES[n.toLowerCase()] === true;
  }

  function isSupported(file) {
    if (window.VP_UI && window.VP_UI.isSupportedMediaFile) {
      return window.VP_UI.isSupportedMediaFile(file);
    }
    return true;
  }

  function entryFile(entry) {
    return new Promise(function (resolve) {
      entry.file(function (f) { resolve(f); }, function () { resolve(null); });
    });
  }

  /** readEntries() returns at most 100 entries per call in Chromium. */
  function readAllEntries(dirEntry, budget) {
    var reader = dirEntry.createReader();
    var all = [];
    return new Promise(function (resolve) {
      function next() {
        if (budget.count >= MAX_SCANNED_ENTRIES) {
          budget.truncated = true;
          resolve(all);
          return;
        }
        reader.readEntries(function (batch) {
          if (!batch || !batch.length) {
            resolve(all);
            return;
          }
          for (var i = 0; i < batch.length; i++) all.push(batch[i]);
          next();
        }, function () { resolve(all); });
      }
      next();
    });
  }

  async function walkDirectory(dirEntry, depth, topFolder, out, budget) {
    if (depth > MAX_DEPTH) {
      budget.truncated = true;
      return;
    }
    var children = await readAllEntries(dirEntry, budget);
    for (var i = 0; i < children.length; i++) {
      var child = children[i];
      if (budget.count >= MAX_SCANNED_ENTRIES) {
        budget.truncated = true;
        return;
      }
      budget.count += 1;
      if (isHiddenName(child.name)) {
        out.skippedHidden += 1;
        continue;
      }
      if (child.isDirectory) {
        await walkDirectory(child, depth + 1, topFolder, out, budget);
      } else if (child.isFile) {
        var file = await entryFile(child);
        if (!file) continue;
        if (!isSupported(file)) {
          out.skippedUnsupported += 1;
          continue;
        }
        out.files.push({ file: file, folderName: topFolder });
      }
    }
  }

  /**
   * Resolve a snapshot into { files: [{file, folderName}], skippedHidden,
   * skippedUnsupported, truncated, hadFolder }.
   * folderName is the top-level dropped folder's name, or null for loose files.
   */
  async function collectDroppedMedia(snapshot) {
    var out = {
      files: [],
      skippedHidden: 0,
      skippedUnsupported: 0,
      truncated: false,
      hadFolder: false,
    };
    var budget = { count: 0, truncated: false };
    if (snapshot.usedEntries) {
      for (var i = 0; i < snapshot.entries.length; i++) {
        var entry = snapshot.entries[i];
        if (isHiddenName(entry.name)) {
          out.skippedHidden += 1;
          continue;
        }
        if (entry.isDirectory) {
          out.hadFolder = true;
          await walkDirectory(entry, 1, entry.name, out, budget);
        } else if (entry.isFile) {
          var file = await entryFile(entry);
          if (!file) continue;
          if (!isSupported(file)) {
            out.skippedUnsupported += 1;
            continue;
          }
          out.files.push({ file: file, folderName: null });
        }
      }
      for (var j = 0; j < snapshot.files.length; j++) {
        addLooseFile(snapshot.files[j], out);
      }
    } else {
      snapshot.files.forEach(function (f) { addLooseFile(f, out); });
    }
    out.truncated = budget.truncated;
    return out;
  }

  function addLooseFile(file, out) {
    if (isHiddenName(file.name)) {
      out.skippedHidden += 1;
    } else if (!isSupported(file)) {
      out.skippedUnsupported += 1;
    } else {
      out.files.push({ file: file, folderName: null });
    }
  }

  window.VP_DROP_FILES = {
    snapshotDrop: snapshotDrop,
    collectDroppedMedia: collectDroppedMedia,
    MAX_DEPTH: MAX_DEPTH,
    MAX_SCANNED_ENTRIES: MAX_SCANNED_ENTRIES,
  };
})();
