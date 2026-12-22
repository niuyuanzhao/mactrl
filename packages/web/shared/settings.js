const fieldTypes = new Set(['string', 'number', 'integer', 'boolean', 'enum', 'json']);
const editorTypes = Object.freeze({ text: 'string', toggle: 'boolean', select: 'enum', textarea: 'string' });
const decimalNumber = /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/;

function validField(normalized) {
  return { valid: true, normalized, errors: [] };
}

function invalidField(message) {
  return { valid: false, normalized: undefined, errors: [message] };
}

/** Validate a field descriptor against raw form input, applying its declared default first. */
export function validateField(spec, rawValue) {
  const { type, required = true, min, max, minLength, maxLength, trim = false, values } = spec;
  if (!fieldTypes.has(type)) return invalidField('Unsupported field type.');
  const raw = rawValue ?? spec.default;
  const emptyString = typeof raw === 'string' && (type === 'string' && !trim ? raw === '' : raw.trim() === '');
  if (raw == null || emptyString) {
    return required ? invalidField('This field is required.') : validField(undefined);
  }

  switch (type) {
    case 'string': {
      if (typeof raw !== 'string') return invalidField('Expected text.');
      const text = trim ? raw.trim() : raw;
      if (typeof minLength === 'number' && text.length < minLength) return invalidField(`Use at least ${minLength} characters.`);
      if (typeof maxLength === 'number' && text.length > maxLength) return invalidField(`Use at most ${maxLength} characters.`);
      return validField(text);
    }
    case 'number':
    case 'integer': {
      let number;
      if (typeof raw === 'string') {
        const trimmed = raw.trim();
        if (!decimalNumber.test(trimmed)) return invalidField('Expected a finite number.');
        number = Number(trimmed);
      } else if (typeof raw === 'number') {
        number = raw;
      } else {
        return invalidField('Expected a finite number.');
      }
      if (!Number.isFinite(number)) return invalidField('Expected a finite number.');
      if (type === 'integer' && !Number.isSafeInteger(number)) return invalidField('Expected a safe integer.');
      if (typeof min === 'number' && number < min) return invalidField(`Minimum value is ${min}.`);
      if (typeof max === 'number' && number > max) return invalidField(`Maximum value is ${max}.`);
      return validField(number);
    }
    case 'boolean':
      if (raw === true || raw === 'true') return validField(true);
      if (raw === false || raw === 'false') return validField(false);
      return invalidField('Expected true or false.');
    case 'enum':
      return Array.isArray(values) && values.includes(raw) ? validField(raw) : invalidField('Choose a listed value.');
    case 'json':
      if (typeof raw !== 'string') return invalidField('Expected JSON text.');
      try {
        return validField(JSON.parse(raw));
      } catch {
        return invalidField('Invalid JSON.');
      }
  }
}

/**
 * Mount schema controls bound to an editable typed draft. emit(key, field, draft) receives
 * validateField results; invalid raw input stays in the editor, not in the typed draft.
 * refresh() reflects draft changes only in inactive, valid fields; dispose() removes controls.
 */
export function mountFields(container, schema, draft, emit) {
  const doc = container.ownerDocument;
  const fields = Object.entries(schema).map(([key, spec]) => {
    const type = Object.hasOwn(editorTypes, spec.type) ? editorTypes[spec.type] : spec.type;
    if (!fieldTypes.has(type)) throw new TypeError(`Unsupported settings field type: ${spec.type}`);
    const field = { ...spec, type };
    const json = type === 'json';
    const toggle = type === 'boolean';
    const select = type === 'enum';
    const values = field.values ?? [];
    const label = doc.createElement('label');
    const caption = doc.createElement('span');
    const control = doc.createElement(select ? 'select' : json || spec.type === 'textarea' ? 'textarea' : 'input');
    if (control.tagName === 'INPUT') {
      control.type = toggle ? 'checkbox' : 'text';
      if (type === 'number' || type === 'integer') control.inputMode = type === 'number' ? 'decimal' : 'numeric';
    }
    control.name = key;
    control.disabled = Boolean(spec.disabled);
    caption.textContent = spec.label ?? key;
    label.append(caption, control);
    const options = values.map((value, i) => {
      const option = doc.createElement('option');
      option.value = String(i);
      option.textContent = spec.optionLabel?.(value) ?? String(value);
      control.append(option);
      return option;
    });
    const unavailable = select ? doc.createElement('option') : null;
    if (unavailable) {
      unavailable.value = '';
      unavailable.disabled = true;
      control.append(unavailable);
    }
    let invalid = false;
    function refresh() {
      if (invalid || doc.activeElement === control) return;
      const value = Object.hasOwn(draft, key) ? draft[key] : spec.default;
      if (toggle) control.checked = value === true || value === 'true';
      else if (select) {
        const index = values.indexOf(value);
        unavailable.hidden = index >= 0;
        unavailable.textContent = value == null ? '' : spec.optionLabel?.(value) ?? String(value);
        control.value = options[index]?.value ?? '';
      } else {
        const text = value === undefined ? '' : json ? JSON.stringify(value, null, 2) : String(value ?? '');
        if (control.value !== text) control.value = text;
      }
    }
    const typeOfEvent = toggle || select ? 'change' : 'input';
    const edit = () => {
      const raw = toggle ? control.checked : select ? values[control.selectedIndex] : control.value;
      const result = validateField(field, raw);
      invalid = !result.valid;
      control.setAttribute('aria-invalid', String(invalid));
      if (result.valid) {
        if (result.normalized === undefined) delete draft[key];
        else Object.defineProperty(draft, key, { value: result.normalized, enumerable: true, configurable: true, writable: true });
      }
      emit?.(key, result, draft);
    };
    control.addEventListener(typeOfEvent, edit);
    refresh();
    return { label, refresh, dispose() { control.removeEventListener(typeOfEvent, edit); label.remove(); } };
  });
  container.append(...fields.map(({ label }) => label));
  return {
    refresh: () => fields.forEach((field) => field.refresh()),
    dispose: () => fields.splice(0).forEach((field) => field.dispose()),
  };
}
