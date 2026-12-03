-- Neutralized (copied) databases must not use the real Nodo key.
UPDATE payment_provider
   SET nodo_api_key = NULL,
       nodo_webhook_secret = NULL;
