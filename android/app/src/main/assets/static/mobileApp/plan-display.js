/* Opacity belongs only to the open viewer, never to a plan or saved project. */
(() => {
    const dock = document.createElement('section');
    dock.className = 'plan-display-dock';
    dock.hidden = true;
    dock.innerHTML = `<label class="plan-opacity-control" for="planAnnotationOpacity">
      Opacidad <output id="planAnnotationOpacityValue" for="planAnnotationOpacity">100 %</output>
      <input id="planAnnotationOpacity" type="range" min="0" max="100" value="100" aria-label="Opacidad de botones y sectores">
    </label>`;
    const slider = dock.querySelector('input'), output = dock.querySelector('output');
    let current = null, opacity = 1;
    function preview() {
        if (!current) return;
        current.viewport.style.setProperty('--plan-annotation-opacity', String(opacity));
        current.viewport.classList.toggle('plan-annotations-hidden', opacity === 0);
        slider.value = String(Math.round(opacity * 100));
        output.value = `${Math.round(opacity * 100)} %`;
    }
    slider.addEventListener('input', () => {
        opacity = Number(slider.value) / 100;
        preview();
    });
    window.planDisplay = {
        flush: () => true,
        render(context) {
            const zoomGroup = document.getElementById?.('pdfZoomGroup');
            if (!context) {
                dock.hidden = true;
                if (zoomGroup) zoomGroup.hidden = true;
                current = null;
                opacity = 1;
                return;
            }
            if (current?.plan !== context.plan) opacity = 1;
            current = context;
            const isPdf = !context.kind || context.kind === 'pdf';
            if (zoomGroup) {
                zoomGroup.hidden = !isPdf;
                if (isPdf && zoomGroup.parentElement !== dock) dock.prepend?.(zoomGroup);
            }
            const frame = context.viewport.closest('.plan-view-frame') || context.viewport;
            if (dock.previousElementSibling !== frame) frame.after(dock);
            dock.hidden = false;
            preview();
        },
    };
})();
