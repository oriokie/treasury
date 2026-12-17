/* Receipt photos straight from the camera (G1).
 *
 * Every file box marked data-camera gets a "Take a photo" button on phones and
 * tablets (coarse pointer). The button opens the rear camera through a hidden
 * input; the photo is then moved into the original box, so the form posts
 * exactly what it posted before and the server needs no change. A box that
 * accepts several files keeps the ones already chosen and adds the photo.
 */
(function () {
  "use strict";
  function coarse() {
    return window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
  }
  function canMove() {
    try { return typeof DataTransfer === "function" && !!new DataTransfer().items; }
    catch (e) { return false; }
  }
  function setup(input) {
    if (input.dataset.cameraReady) return;
    input.dataset.cameraReady = "1";
    var cam = document.createElement("input");
    cam.type = "file";
    cam.accept = "image/*";
    cam.setAttribute("capture", "environment");
    cam.hidden = true;
    cam.tabIndex = -1;
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-sm camera-btn";
    btn.textContent = "\uD83D\uDCF7 Take a photo";
    btn.setAttribute("aria-label", "Take a photo with the camera");
    var note = document.createElement("span");
    note.className = "muted small camera-note";
    note.setAttribute("aria-live", "polite");
    btn.addEventListener("click", function () { cam.click(); });
    cam.addEventListener("change", function () {
      if (!cam.files || !cam.files.length) return;
      var dt = new DataTransfer();
      if (input.multiple && input.files) {
        for (var i = 0; i < input.files.length; i++) dt.items.add(input.files[i]);
      }
      dt.items.add(cam.files[0]);
      input.files = dt.files;
      input.dispatchEvent(new Event("change", { bubbles: true }));
      note.textContent = input.files.length === 1 ? " Photo added." : " " + input.files.length + " files ready.";
      cam.value = "";
    });
    input.insertAdjacentElement("afterend", note);
    input.insertAdjacentElement("afterend", btn);
    input.insertAdjacentElement("afterend", cam);
  }
  function scan(root) {
    if (!coarse() || !canMove()) return;
    (root || document).querySelectorAll('input[type="file"][data-camera]').forEach(setup);
  }
  document.addEventListener("DOMContentLoaded", function () { scan(document); });
  document.addEventListener("htmx:afterSwap", function (e) { scan(e.target); });
})();
