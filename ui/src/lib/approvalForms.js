const isObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);
const isString = (value) => typeof value === 'string';
const isCount = (value) => Number.isSafeInteger(value) && value >= 0;
const metadata = ['type', 'title', 'description', 'default'];

export const formatExamples = {
  email: 'name@example.com',
  uri: 'https://example.com',
  date: 'YYYY-MM-DD',
  'date-time': 'YYYY-MM-DDThh:mm:ssZ',
};

function requireSupported(condition) {
  if (!condition) throw new Error('Unsupported approval form');
}

function checkKeys(schema, allowed) {
  requireSupported(isObject(schema) && Object.keys(schema).every((key) => allowed.includes(key)));
}

function checkBounds(schema, minimum, maximum, isBound) {
  requireSupported(!Object.hasOwn(schema, minimum) || isBound(schema[minimum]));
  requireSupported(!Object.hasOwn(schema, maximum) || isBound(schema[maximum]));
  requireSupported(!(schema[minimum] > schema[maximum]));
}

function enumChoices(values, titles) {
  requireSupported(Array.isArray(values) && values.length > 0 && values.every(isString));
  requireSupported(titles === undefined ||
    (Array.isArray(titles) && titles.length === values.length && titles.every(isString)));
  return values.map((value, index) => ({ value, label: titles?.[index] || value || '(empty string)' }));
}

function titledChoices(choices) {
  requireSupported(Array.isArray(choices) && choices.length > 0);
  return choices.map((choice) => {
    checkKeys(choice, ['const', 'title']);
    requireSupported(isString(choice.const) && (choice.title === undefined || isString(choice.title)));
    return { value: choice.const, label: choice.title || choice.const || '(empty string)' };
  });
}

function readField(schema, key, id, required) {
  requireSupported(isObject(schema));
  requireSupported(schema.title === undefined || isString(schema.title));
  requireSupported(schema.description === undefined || isString(schema.description));
  const field = { id, key, label: schema.title || key, schema, required, kind: schema.type };

  if (schema.type === 'string' && Object.hasOwn(schema, 'enum')) {
    checkKeys(schema, [...metadata, 'enum', 'enumNames']);
    field.kind = 'choice';
    field.choices = enumChoices(schema.enum, schema.enumNames);
  } else if (schema.type === 'string' && Object.hasOwn(schema, 'oneOf')) {
    checkKeys(schema, [...metadata, 'oneOf']);
    field.kind = 'choice';
    field.choices = titledChoices(schema.oneOf);
  } else if (schema.type === 'array') {
    checkKeys(schema, [...metadata, 'items', 'minItems', 'maxItems', 'uniqueItems']);
    checkBounds(schema, 'minItems', 'maxItems', isCount);
    requireSupported(schema.uniqueItems === undefined || typeof schema.uniqueItems === 'boolean');
    requireSupported(isObject(schema.items));
    if (Object.hasOwn(schema.items, 'anyOf')) {
      checkKeys(schema.items, ['anyOf', 'type']);
      requireSupported(schema.items.type === undefined || schema.items.type === 'string');
      field.choices = titledChoices(schema.items.anyOf);
    } else {
      checkKeys(schema.items, ['type', 'enum']);
      requireSupported(schema.items.type === 'string');
      field.choices = enumChoices(schema.items.enum);
    }
  } else if (schema.type === 'string') {
    checkKeys(schema, [...metadata, 'minLength', 'maxLength', 'pattern', 'format']);
    checkBounds(schema, 'minLength', 'maxLength', isCount);
    requireSupported(schema.format === undefined || Object.hasOwn(formatExamples, schema.format));
    requireSupported(schema.pattern === undefined || isString(schema.pattern));
  } else if (schema.type === 'number' || schema.type === 'integer') {
    checkKeys(schema, [...metadata, 'minimum', 'maximum']);
    checkBounds(schema, 'minimum', 'maximum', Number.isFinite);
  } else {
    requireSupported(schema.type === 'boolean');
    checkKeys(schema, metadata);
    field.choices = [{ value: true, label: 'Yes' }, { value: false, label: 'No' }];
  }

  if (field.choices) {
    requireSupported(new Set(field.choices.map(({ value }) => value)).size === field.choices.length);
  }
  const hasDefault = Object.hasOwn(schema, 'default');
  if (hasDefault) requireSupported(!approvalFieldError(field, schema.default));
  field.included = required || hasDefault;
  field.value = hasDefault ? schema.default : { string: '', array: [] }[field.kind];
  field.error = '';
  return field;
}

export function readApprovalForms(forms) {
  requireSupported(Array.isArray(forms));
  const keys = new Set();
  return forms.map(({ key, message, requestedSchema }, index) => {
    requireSupported(isString(key) && !keys.has(key) && isString(message));
    keys.add(key);
    checkKeys(requestedSchema, ['type', 'properties', 'required', 'additionalProperties', '$schema', 'title', 'description']);
    const { type, properties, required = [], additionalProperties } = requestedSchema;
    requireSupported(type === 'object' && isObject(properties) && Array.isArray(required));
    requireSupported(additionalProperties === undefined || typeof additionalProperties === 'boolean');
    requireSupported(required.every((name) => isString(name) && Object.hasOwn(properties, name)));
    const fields = Object.entries(properties).map(([name, schema], fieldIndex) =>
      readField(schema, name, `approval-${index}-${fieldIndex}`, required.includes(name)),
    );
    return { key, message, fields };
  });
}

function validDate(value) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const date = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(date.valueOf()) && date.toISOString().startsWith(value);
}

function validFormat(value, format) {
  switch (format) {
    case 'email':
      return /^[^\s@]+@[^\s@]+$/.test(value);
    case 'uri':
      return /^\S+$/.test(value) && URL.canParse(value);
    case 'date':
      return validDate(value);
    case 'date-time': {
      const [date, time, extra] = value.split(/[Tt]/);
      return extra === undefined && validDate(date) &&
        /^(?:[01]\d|2[0-3]):[0-5]\d:(?:[0-5]\d|60)(?:\.\d+)?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.test(time);
    }
    default:
      return true;
  }
}

export function approvalFieldError(field, value) {
  const { schema, kind, choices } = field;
  if (kind === 'array') {
    if (!Array.isArray(value) || value.some((item) => !choices.some((choice) => choice.value === item))) {
      return 'Choose from the listed options.';
    }
    if (schema.uniqueItems && new Set(value).size !== value.length) return 'Choose each option once.';
    if (value.length < schema.minItems) return `Choose at least ${schema.minItems} options.`;
    if (value.length > schema.maxItems) return `Choose at most ${schema.maxItems} options.`;
  } else if (choices) {
    if (!choices.some((choice) => choice.value === value)) return 'Choose an option.';
  } else if (kind === 'string') {
    if (!isString(value)) return 'Enter text.';
    const length = [...value].length;
    if (length < schema.minLength) return `Enter at least ${schema.minLength} characters.`;
    if (length > schema.maxLength) return `Enter at most ${schema.maxLength} characters.`;
    if (!validFormat(value, schema.format)) return `Use the format ${formatExamples[schema.format]}.`;
  } else {
    if (kind === 'integer' && !Number.isSafeInteger(value)) return 'Enter a whole number within the supported range.';
    if (!Number.isFinite(value)) return 'Enter a number.';
    if (value < schema.minimum) return `Enter a number of at least ${schema.minimum}.`;
    if (value > schema.maximum) return `Enter a number of at most ${schema.maximum}.`;
  }
  return '';
}
