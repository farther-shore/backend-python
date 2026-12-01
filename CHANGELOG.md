# Changelog

## 0.1.0

First release.

- Request verification for backends behind the Farther Shore gateway, with
  middleware for ASGI and WSGI and integrations for FastAPI, Starlette, Flask
  and Django.
- The verified caller, permission checks, and usage reporting on response
  headers or after the response, including a meter for streamed responses.
- Platform webhooks on `POST /_fs/webhooks`.
- `farthershore_backend.testing`: a fake platform and request signer for your
  own tests.
