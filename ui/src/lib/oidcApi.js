import { request } from './api.js';

const path = '/auth/api/oidc';

export const oidcApi = {
  status: () => request(path),
  saveProvider: (provider) =>
    request(`${path}/provider`, { method: 'POST', body: JSON.stringify(provider) }),
  removeProvider: () => request(`${path}/provider`, { method: 'DELETE' }),
  link: () => request(`${path}/link`, { method: 'POST', body: '{}' }),
  unlink: () => request(`${path}/link`, { method: 'DELETE' }),
  login: (return_to) =>
    request(`${path}/login`, { method: 'POST', body: JSON.stringify({ return_to }) }),
};
