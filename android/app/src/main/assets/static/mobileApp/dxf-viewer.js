/* Native SVG navigation: mouse/touch pan, wheel/pinch zoom and motor selection. */
class DxfViewer {
    constructor(container, onSelect) {
        this.container = container;
        this.onSelect = onSelect;
        this.pointers = new Map();
        this.pins = new Map();
        container.addEventListener('pointerdown', (event) => this.pointerDown(event));
        container.addEventListener('pointermove', (event) => this.pointerMove(event));
        container.addEventListener('pointerup', (event) => this.pointerUp(event));
        container.addEventListener('pointercancel', (event) => this.pointerUp(event, true));
        container.addEventListener('wheel', (event) => {
            if (!this.svg) return;
            event.preventDefault();
            this.zoom(Math.exp(-Math.max(-100, Math.min(100, event.deltaY)) * 0.005), event.clientX, event.clientY);
        }, { passive: false });
        container.addEventListener('keydown', (event) => {
            const motor = event.target.closest('[data-motor-id]');
            const movement = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
            if (motor && this.moving && movement && this.onMove) {
                event.preventDefault();
                const pin = this.pins.get(Number(motor.dataset.motorId));
                const step = 10 / (this.svg.getScreenCTM()?.a || 1);
                this.onMove(pin.motor.id, { svg_x: pin.motor.svg_x + movement[0]*step, svg_y: pin.motor.svg_y + movement[1]*step });
                return;
            }
            if (motor && (event.key === 'Enter' || event.key === ' ')) {
                event.preventDefault();
                this.onSelect(Number(motor.dataset.motorId));
                return;
            }
            if (!this.svg) return;
            const deltas = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
            if (deltas[event.key]) {
                event.preventDefault();
                const [dx, dy] = deltas[event.key];
                this.view.x += dx * this.view.width * 0.1;
                this.view.y += dy * this.view.height * 0.1;
                this.update();
            } else if (event.key === '+' || event.key === '=') this.zoom(1.4);
            else if (event.key === '-') this.zoom(1 / 1.4);
            else if (event.key === '0') this.fit();
        });
        new ResizeObserver(() => this.updatePins()).observe(container);
    }

    load(source, motors) {
        const parsed = new DOMParser().parseFromString(source, 'image/svg+xml');
        if (parsed.querySelector('parsererror') || parsed.documentElement.localName !== 'svg') {
            throw new Error('No se pudo mostrar el plano DXF.');
        }
        this.clear();
        this.svg = document.importNode(parsed.documentElement, true);
        this.svg.removeAttribute('width');
        this.svg.removeAttribute('height');
        this.svg.setAttribute('aria-label', 'Plano DXF con motores seleccionables');
        this.container.replaceChildren(this.svg);
        const box = this.svg.viewBox.baseVal;
        this.initial = { x: box.x, y: box.y, width: box.width, height: box.height };
        this.view = { ...this.initial };
        this.motorLayer = this.element('g', { class: 'motor-layer' });
        this.svg.append(this.motorLayer);
        for (const motor of motors) this.addMotor(motor);
        this.update();
    }

    addMotor(motor) {
        if (!this.motorLayer || this.pins.has(motor.id)) return;
        const group = this.element('g', {
            'data-motor-id': motor.id, class: `motor-target${motor.excel ? ' has-excel' : ''}`, tabindex: '0',
            role: 'button', 'aria-pressed': 'false',
        });
        const title = this.element('title');
        const [x, y, width, height] = motor.svg_bounds;
        const bounds = this.element('rect', { x, y, width, height, class: 'motor-bounds' });
        const hit = this.element('circle', {cx: motor.svg_x, cy: motor.svg_y, class: 'motor-pin-hit'});
        const circle = this.element('circle', {cx: motor.svg_x, cy: motor.svg_y, class: 'motor-pin'});
        const label = this.element('text', {class: 'motor-label', x: 0, y: 0});
        const hover = this.element('text', {class: 'motor-hover-name', x: 0, 'font-size': 12});
        const area = this.element(motor.area_shape === 'rectangle' ? 'rect' : 'ellipse', {class:'motor-coverage'});
        group.append(title, area, bounds, hit, circle, label, hover);
        this.motorLayer.append(group);
        this.pins.set(motor.id, {group, hit, circle, label, hover, area, motor});
        this.updateButtonAppearance(motor);
    }

    labelColor(color) {
        const hex = /^#[0-9a-f]{6}$/i.test(color || '') ? color : '#2563eb';
        const rgb = hex.slice(1).match(/../g).map(value => parseInt(value, 16));
        const luminance = rgb.reduce((sum, value, channel) => {
            const normalized = value / 255;
            return sum + [.2126, .7152, .0722][channel] * (normalized <= .04045 ? normalized / 12.92 : ((normalized + .055) / 1.055) ** 2.4);
        }, 0);
        return luminance > .179 ? '#0f172a' : '#ffffff';
    }

    setPendingMarker(marker) {
        if (!marker && !this.pendingPin) return;
        this.pendingPin?.group.remove();
        this.pendingPin = null;
        if (!marker || !this.motorLayer) return;
        const group = this.element('g', {class: 'motor-target plan-pin-pending', 'aria-hidden': 'true'});
        const circle = this.element('circle', {cx: marker.x, cy: marker.y, class: 'motor-pin'});
        const label = this.element('text', {class: 'motor-label', x: 0, y: 0});
        const fill = marker.color || defaultPlanButtonColor;
        circle.style.fill = fill;
        label.textContent = marker.named ? '' : String(marker.number);
        label.style.fill = this.labelColor(fill);
        group.append(circle, label);
        this.motorLayer.append(group);
        this.pendingPin = {group, circle, label, motor: {svg_x: marker.x, svg_y: marker.y, button_scale: marker.scale}};
        this.updatePins();
    }

    updateButtonAppearance(motor) {
        const pin = this.pins.get(motor.id);
        if (!pin) return;
        const index = [...this.pins.keys()].indexOf(motor.id) + 1;
        const customName = (motor.name || '').trim();
        const displayName = customName || `Botón ${index}`;
        const fill = motor.button_color || defaultPlanButtonColor;
        pin.group.querySelector('title').textContent = `${displayName} · X: ${motor.x} · Y: ${motor.y}`;
        pin.group.setAttribute('aria-label', `${displayName}, X ${motor.x}, Y ${motor.y}`);
        pin.circle.style.fill = fill;
        pin.label.textContent = customName ? '' : String(index);
        pin.label.style.fill = this.labelColor(fill);
        pin.hover.textContent = displayName;
        pin.area.style.fill = fill;
        pin.area.style.pointerEvents = 'none';
        pin.area.style.display = motor.has_area ? '' : 'none';
        if (pin.area.localName !== (motor.area_shape === 'rectangle' ? 'rect' : 'ellipse')) {
            const replacement = this.element(motor.area_shape === 'rectangle' ? 'rect' : 'ellipse', {class:'motor-coverage'});
            pin.area.replaceWith(replacement); pin.area = replacement; this.updateButtonAppearance(motor);
        }
    }

    setDisplaySettings(settings) { this.displaySettings = settings; }

    element(name, attributes = {}) {
        const element = document.createElementNS('http://www.w3.org/2000/svg', name);
        for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
        return element;
    }

    clear() {
        this.container.replaceChildren();
        this.pointers.clear();
        this.pins.clear();
        this.svg = null;
        this.motorLayer = null;
        this.pendingPin = null;
        this.placing = this.moving = false;
        this.container.classList.remove('placing-marker', 'moving-markers', 'dragging');
        this.gesture = false;
    }

    select(id) {
        for (const [motorId, pin] of this.pins) {
            pin.group.classList.toggle('selected', motorId === id);
            pin.group.setAttribute('aria-pressed', String(motorId === id));
            pin.group.classList.toggle('has-excel', Boolean(pin.motor.excel));
        }
        // Keep the selected motor visible when symbols overlap.
        const pin = this.pins.get(id);
        if (pin) pin.group.parentNode.append(pin.group);
    }

    focusMotor(id) {
        const pin = this.pins.get(id);
        if (!pin) return;
        this.view.x = pin.motor.svg_x - this.view.width / 2;
        this.view.y = pin.motor.svg_y - this.view.height / 2;
        this.update();
    }

    update() {
        if (!this.svg) return;
        this.svg.setAttribute('viewBox', `${this.view.x} ${this.view.y} ${this.view.width} ${this.view.height}`);
        this.updatePins();
    }

    updatePins() {
        if (!this.svg) return;
        this.container.dispatchEvent(new Event('plan-view-changed'));
        const scale = this.svg.getScreenCTM()?.a;
        if (!scale) return;
        const density = this.pinDensity();
        for (const pin of this.pins.values()) {
            const { area, motor } = pin;
            this.positionPin(pin, scale, density);
            const rx = (motor.area_radius_x || .05)*this.initial.width, ry = (motor.area_radius_y || .05)*this.initial.height;
            const attrs = motor.area_shape === 'rectangle' ? {x:motor.svg_x-rx,y:motor.svg_y-ry,width:rx*2,height:ry*2} : {cx:motor.svg_x,cy:motor.svg_y,rx,ry};
            for (const [key,value] of Object.entries(attrs)) area.setAttribute(key,value);
        }
        if (this.pendingPin) this.positionPin(this.pendingPin, scale, density);
    }

    pinDensity() { return Number(getComputedStyle(this.container).getPropertyValue('--pin-density')) || 1; }

    positionPin(pin, scale, density) {
        const { motor, label, hover } = pin;
        this.resizePin(pin, motor.button_scale ?? 1, scale, density);
        // Keep text in pixel-sized local coordinates even in very large drawings.
        const transform = `translate(${motor.svg_x} ${motor.svg_y}) scale(${1 / scale})`;
        label.setAttribute('transform', transform);
        hover?.setAttribute('transform', transform);
    }

    resizePin(pin, size, scale = this.svg?.getScreenCTM()?.a, density = this.pinDensity()) {
        if (!scale || !pin) return;
        const scaledSize = size * density;
        pin.circle.setAttribute('r', 12 * scaledSize / scale);
        pin.hit?.setAttribute('r', density < 1 ? 13 / scale : 0);
        pin.label.setAttribute('font-size', 11 * scaledSize);
        pin.hover?.setAttribute('y', 16 * scaledSize + 13);
    }

    fit() {
        if (!this.svg) return;
        this.view = { ...this.initial };
        this.update();
    }

    focusNormalizedBox(bounds, { minRelativeZoom = 1.35, maxRelativeZoom = 2.5, padding = 1.85 } = {}) {
        if (!this.svg || !this.initial || !bounds) return false;
        const minX = Math.max(0, Math.min(1, Number(bounds.minX) || 0));
        const minY = Math.max(0, Math.min(1, Number(bounds.minY) || 0));
        const maxX = Math.max(minX, Math.min(1, Number(bounds.maxX) ?? minX));
        const maxY = Math.max(minY, Math.min(1, Number(bounds.maxY) ?? minY));
        const boxNormW = Math.max(0.02, maxX - minX);
        const boxNormH = Math.max(0.02, maxY - minY);
        const zoomByBox = Math.min(1 / (boxNormW * padding), 1 / (boxNormH * padding));
        const zoomFactor = Math.max(minRelativeZoom, Math.min(maxRelativeZoom, zoomByBox));
        const width = Math.max(this.initial.width / 100, Math.min(this.initial.width * 4, this.initial.width / zoomFactor));
        const height = this.initial.height * (width / this.initial.width);
        const centerX = this.initial.x + ((minX + maxX) / 2) * this.initial.width;
        const centerY = this.initial.y + ((minY + maxY) / 2) * this.initial.height;
        this.view = {
            x: centerX - width / 2,
            y: centerY - height / 2,
            width,
            height,
        };
        this.update();
        return true;
    }

    zoom(factor, clientX, clientY) {
        if (!this.svg) return;
        const rect = this.container.getBoundingClientRect();
        const point = this.svg.createSVGPoint();
        point.x = clientX ?? rect.left + rect.width / 2;
        point.y = clientY ?? rect.top + rect.height / 2;
        const anchor = point.matrixTransform(this.svg.getScreenCTM().inverse());
        const width = Math.max(this.initial.width / 100, Math.min(this.initial.width * 4, this.view.width / factor));
        const ratio = width / this.view.width;
        this.view.x = anchor.x - (anchor.x - this.view.x) * ratio;
        this.view.y = anchor.y - (anchor.y - this.view.y) * ratio;
        this.view.width = width;
        this.view.height *= ratio;
        this.update();
    }

    pointerDown(event) {
        if (!this.svg || event.button !== 0) return;
        event.preventDefault();
        const target = event.target.closest('[data-motor-id]');
        this.pointers.set(event.pointerId, {
            x: event.clientX, y: event.clientY, startX: event.clientX, startY: event.clientY,
            motorId: target ? Number(target.dataset.motorId) : null, moved: false,
        });
        this.container.setPointerCapture(event.pointerId);
        if (this.pointers.size > 1) this.gesture = true;
        this.container.classList.add('dragging');
    }

    pointerMove(event) {
        const pointer = this.pointers.get(event.pointerId);
        if (!pointer || !this.svg) return;
        const previous = [...this.pointers.values()].map((item) => ({ ...item }));
        const moveThreshold = event.pointerType === 'touch' ? 14 : 6;
        pointer.moved ||= Math.hypot(event.clientX - pointer.startX, event.clientY - pointer.startY) > moveThreshold;
        pointer.x = event.clientX;
        pointer.y = event.clientY;
        if (this.placing && !pointer.moved && this.pointers.size === 1 && !this.gesture) {
            return;
        }
        if (this.moving && pointer.motorId !== null && this.pointers.size === 1 && !this.gesture) {
            const pin = this.pins.get(pointer.motorId);
            const scale = this.svg.getScreenCTM().a;
            pin?.group.setAttribute('transform', `translate(${(event.clientX-pointer.startX)/scale} ${(event.clientY-pointer.startY)/scale})`);
            return;
        }
        const current = [...this.pointers.values()];
        const center = (items) => ({
            x: items.reduce((sum, item) => sum + item.x, 0) / items.length,
            y: items.reduce((sum, item) => sum + item.y, 0) / items.length,
        });
        const before = center(previous);
        const after = center(current);
        const scale = this.svg.getScreenCTM().a;
        this.view.x -= (after.x - before.x) / scale;
        this.view.y -= (after.y - before.y) / scale;
        this.update();
        if (current.length === 2) {
            const distance = (items) => Math.hypot(items[0].x - items[1].x, items[0].y - items[1].y);
            const oldDistance = distance(previous);
            if (oldDistance > 0) this.zoom(distance(current) / oldDistance, after.x, after.y);
        }
    }

    pointerUp(event, cancelled = false) {
        const pointer = this.pointers.get(event.pointerId);
        if (!pointer) return;
        this.pointers.delete(event.pointerId);
        if (this.container.hasPointerCapture(event.pointerId)) this.container.releasePointerCapture(event.pointerId);
        const pin = this.pins.get(pointer.motorId);
        pin?.group.removeAttribute('transform');
        if (!cancelled && pointer.moved && !this.gesture && this.moving && pin && this.onMove) {
            const scale = this.svg.getScreenCTM().a;
            this.onMove(pointer.motorId, { svg_x: pin.motor.svg_x + (event.clientX-pointer.startX)/scale, svg_y: pin.motor.svg_y + (event.clientY-pointer.startY)/scale });
        }
        if (!cancelled && !pointer.moved && !this.gesture) {
            if (this.placing && this.onPlace) {
                const point = this.svg.createSVGPoint();
                point.x = event.clientX;
                point.y = event.clientY;
                const position = point.matrixTransform(this.svg.getScreenCTM().inverse());
                this.onPlace(position.x, position.y);
            } else if (pointer.motorId !== null) this.onSelect(pointer.motorId);
        }
        if (!this.pointers.size) {
            this.gesture = false;
            this.container.classList.remove('dragging');
        }
    }
}
window.DxfViewer = DxfViewer;
