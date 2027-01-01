import { request } from './api.js';

const collection = '/auth/api/backends';
const item = (name) => `${collection}/${encodeURIComponent(name)}`;

export const backendApi = {
  create: (config) =>
    request(collection, { method: 'POST', body: JSON.stringify(config) }),
  update: (name, config) =>
    request(item(name), { method: 'PUT', body: JSON.stringify(config) }),
  setEnabled: (name, enabled) =>
    request(item(name), { method: 'PATCH', body: JSON.stringify({ enabled }) }),
  remove: (name) => request(item(name), { method: 'DELETE' }),
};
