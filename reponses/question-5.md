# Labo 06 – Réponse à la question 5

## Question 5

> Quel endpoint avez-vous appelé pour générer une transaction de paiement ? Quelles informations de la commande avez-vous utilisées ?

### Endpoints appelés

`CreatePaymentHandler` fait **deux appels**, tous les deux à travers KrakenD (`config.API_GATEWAY_URL`, soit `http://api-gateway:8080` dans Docker) :

1. **`GET /store-manager-api/orders/{order_id}`** pour lire la commande et obtenir son `total_amount`. L'orchestrateur ne connaît que les articles et l'utilisateur ; c'est le Store Manager qui calcule le montant à partir des prix des produits.
2. **`POST /payments-api/payments`** pour créer la transaction de paiement. KrakenD redirige cette requête vers `POST /payments` du Payments API (`payments_api:5009`).

Les deux routes sont déclarées dans `config/krakend.json` (`log430-labo5`, branche `labo6-setup`) :

```json
{
  "endpoint": "/store-manager-api/orders/{order_id}",
  "method": "GET",
  "backend": [{ "url_pattern": "/orders/{order_id}", "host": ["http://store_manager:5000"] }]
},
{
  "endpoint": "/payments-api/payments",
  "method": "POST",
  "backend": [{ "url_pattern": "/payments", "host": ["http://payments_api:5009"] }]
}
```

Côté Payments API, `POST /payments` lit trois champs du corps de la requête et retourne l'ID du paiement créé (`src/controllers/payment_controller.py` de `log430-labo5-payment`) :

```python
def add_payment(request):
    payload = request.get_json() or {}
    user_id = payload.get('user_id')
    order_id = payload.get('order_id')
    total_amount = payload.get('total_amount')
    result = create_payment(order_id, user_id, total_amount)
    if isinstance(result, numbers.Number):
        return {"payment_id": result}
    else:
        return {"error": str(result)}
```

### Informations de la commande utilisées

| Champ envoyé | D'où il vient |
|---|---|
| `order_id` | ID retourné par `CreateOrderHandler` à l'étape 1 |
| `user_id` | `order_data['user_id']`, reçu par l'orchestrateur dans `POST /saga/order` |
| `total_amount` | réponse de `GET /orders/{order_id}` (valeur stockée dans Redis par le Store Manager) |
| `items` | utilisés seulement par `rollback()`, pour remettre les quantités en stock |

```python
def run(self):
    """Call payment microservice to generate payment transaction"""
    try:
        # 1) Lire la commande (via KrakenD) pour obtenir le total_amount calculé par le Store Manager
        response = requests.get(f'{config.API_GATEWAY_URL}/store-manager-api/orders/{self.order_id}')
        order = response.json() if response.ok else {}
        if not order or 'total_amount' not in order:
            self.logger.error(f"CreatePayment a échoué : commande {self.order_id} introuvable (...)")
            return self.rollback()
        self.total_amount = float(order['total_amount'])

        # 2) Créer la transaction de paiement dans le Payments API (via KrakenD)
        response = requests.post(f'{config.API_GATEWAY_URL}/payments-api/payments',
            json={
                "user_id": self.order_data['user_id'],
                "order_id": self.order_id,
                "total_amount": self.total_amount
            },
            headers={'Content-Type': 'application/json'}
        )
        data = response.json() if response.ok else {}

        # Le Payments API peut répondre 201 avec {"error": ...} : on vérifie donc la présence de payment_id
        if data.get('payment_id'):
            self.payment_id = data['payment_id']
            self.logger.debug("Transition d'état: CreatePayment -> PAYMENT_CREATED")
            return OrderSagaState.PAYMENT_CREATED
        else:
            return self.rollback()

    except Exception as e:
        self.logger.error("CreatePayment a échoué : " + str(e))
        return self.rollback()
```

Deux remarques :
- Redis renvoie toutes les valeurs sous forme de chaînes (`"33.0"`), d'où le `float(...)` sur `total_amount`.
- `add_payment()` retourne un code **201 même en cas d'erreur** (`{"error": ...}`). Vérifier seulement `response.ok` ne suffit donc pas : on vérifie que `payment_id` est présent dans la réponse.

### Compensation (`rollback()`)

Si le paiement ne peut pas être créé, on compense l'étape précédente (`DecreaseStock`) : les articles de la commande sont remis en stock avec le même endpoint qu'à la question 4, `PUT /store-manager-api/stocks`, mais avec l'opération `"+"`. La saga passe ensuite à `STOCK_INCREASED`, puis `DeleteOrderHandler` supprime la commande (activité 4).

```python
def rollback(self):
    """ Call StoreManager to restore stock quantities if payment transaction creation fails """
    # Compensation de DecreaseStock : on remet en stock les articles de la commande (opération "+")
    try:
        response = requests.put(f'{config.API_GATEWAY_URL}/store-manager-api/stocks',
            json={
                "items": self.order_data['items'],
                "operation": "+"
            },
            headers={'Content-Type': 'application/json'}
        )
        if not response.ok:
            self.logger.error(f"La remise en stock de la commande {self.order_id} a échoué : ...")
    except Exception as e:
        self.logger.error(f"La remise en stock de la commande {self.order_id} a échoué : " + str(e))

    # Même si la compensation échoue, on passe à l'état suivant (pas de rollback sur les rollbacks)
    self.logger.debug("Transition d'état: CreatePaymentFailure -> STOCK_INCREASED")
    return OrderSagaState.STOCK_INCREASED
```

### Vérification

**Flux normal** : `POST /saga/order` avec `{"user_id": 1, "items": [{"product_id": 3, "quantity": 2}, {"product_id": 2, "quantity": 4}]}` (collection Postman de l'orchestrateur).

<!-- Coller ici les logs de l'orchestrateur (Docker Desktop > Logs) -->

**Échec et compensation** : on arrête le conteneur `payments_api`, puis on relance la même requête. La saga doit passer par `CreatePaymentFailure -> STOCK_INCREASED` puis `DeleteOrder -> ORDER_DELETED`, la commande doit être supprimée et le stock doit revenir à sa valeur d'avant.

### Vérification

**Flux normal** : `POST /saga/order` avec `{"user_id": 1, "items": [{"product_id": 3, "quantity": 2}, {"product_id": 2, "quantity": 4}]}`. Les logs de l'orchestrateur suivent le chemin optimal de la machine à états. Le paiement 3 est créé pour la commande 3 avec le montant calculé par le Store Manager (249,50 $) :

```txt
2026-11-28 15:26:05 - Controller - DEBUG - État initial
2026-11-28 15:26:05 - Handler - DEBUG - Transition d'état: CreateOrder -> ORDER_CREATED
2026-11-28 15:26:05 - Handler - DEBUG - Transition d'état: DecreaseStock -> STOCK_DECREASED
2026-11-28 15:26:06 - Handler - DEBUG - Paiement 3 créé pour la commande 3 (249.5 $)
2026-11-28 15:26:06 - Handler - DEBUG - Transition d'état: CreatePayment -> PAYMENT_CREATED
2026-11-28 15:26:06 - Controller - DEBUG - Transition à l'état terminal
"POST /saga/order HTTP/1.1" 200 -
```

**Échec et compensation** : quand la création du paiement échoue (le Payments API répond 500), l'orchestrateur remet les articles en stock (`PUT /stocks` avec `"+"`), puis supprime la commande (`DELETE /orders/{id}`). La saga se termine avec un code 500 et la commande n'existe plus :

```txt
2026-11-28 15:24:20 - Controller - DEBUG - État initial
2026-11-28 15:24:20 - Handler - DEBUG - Transition d'état: CreateOrder -> ORDER_CREATED
2026-11-28 15:24:20 - Handler - DEBUG - Transition d'état: DecreaseStock -> STOCK_DECREASED
2026-11-28 15:24:20 - Handler - ERROR - CreatePayment a échoué : 500 -
2026-11-28 15:24:20 - Handler - DEBUG - Transition d'état: CreatePaymentFailure -> STOCK_INCREASED
2026-11-28 15:24:20 - Handler - DEBUG - Transition d'état: DeleteOrder -> ORDER_DELETED
2026-11-28 15:24:20 - Controller - DEBUG - Transition à l'état terminal
"POST /saga/order HTTP/1.1" 500 -
```