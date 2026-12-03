# Labo 06 – Question 6

> Quelle est la différence entre appeler l'orchestrateur Saga et appeler directement les endpoints des services individuels ? Quels sont les avantages et inconvénients de chaque approche ?

## Activité 6 : la saga complète

### 1. Un seul appel à l'orchestrateur

Avec la collection Postman de l'orchestrateur (`docs/collections/saga_orchestrator.json`), on envoie une seule requête :

```http
POST http://localhost:5123/saga/order
Content-Type: application/json

{ "user_id": 1, "items": [{ "product_id": 3, "quantity": 2 }, { "product_id": 2, "quantity": 4 }] }
```

![Réponse de l'orchestrateur](images/q6-postman-saga.png)

```json
{ "order_id": 1, "status": "OK" }
```

Les logs de l'orchestrateur (`docker compose logs saga_orchestrator`) montrent le passage par chaque état de la machine à états :

```txt
2026-11-30 02:47:20 - Controller - DEBUG - État initial
2026-11-30 02:47:20 - Handler - DEBUG - Transition d'état: CreateOrder -> ORDER_CREATED
2026-11-30 02:47:20 - Handler - DEBUG - Transition d'état: DecreaseStock -> STOCK_DECREASED
2026-11-30 02:47:20 - Handler - DEBUG - Paiement 3 créé pour la commande 1 (249.5 $)
2026-11-30 02:47:20 - Handler - DEBUG - Transition d'état: CreatePayment -> PAYMENT_CREATED
2026-11-30 02:47:20 - Controller - DEBUG - Transition à l'état terminal
172.23.0.1 - - [30/Nov/2026 02:47:20] "POST /saga/order HTTP/1.1" 200 -
```

### 2. Vérification dans chaque service (Postman)

**Store Manager : la commande existe** (`GET localhost:5000/orders/1`).

![Commande 1 dans le Store Manager](images/q6-postman-order.png)

```json
{ "items": "[{\"product_id\": 3, \"quantity\": 2}, {\"product_id\": 2, \"quantity\": 4}]",
  "payment_link": "", "total_amount": "249.5", "user_id": "1" }
```

**Store Manager : le stock a été retiré** (`GET localhost:5000/stocks/3`). Le produit 3 avait un stock initial de 2, et la saga en a commandé 2.

![Stock du produit 3 après la saga](images/q6-postman-stock.png)

```json
{ "product_id": 3, "quantity": 0 }
```

**Payments API : la transaction de paiement existe** (`GET localhost:5009/payments/3`). Elle a le même `order_id`, le même montant et le même `user_id` que la commande. `is_paid` vaut `false`, ce qui est normal : la saga crée la transaction de paiement, mais le paiement lui-même se fait plus tard, par le client.

![Paiement 3 dans le Payments API](images/q6-postman-payment.png)

```json
{ "id": 3, "is_paid": false, "order_id": 1, "total_amount": 249.5, "user_id": 1 }
```

Les trois services sont donc cohérents après un seul appel.

### 3. La trace complète dans Jaeger

Dans Jaeger (`http://localhost:16686`, service `saga-orchestrator`), cet appel unique produit **une seule trace** de **34 spans**, qui traverse **4 services** : `saga-orchestrator`, `krakend-gateway`, `store-manager` et `payments-api`. La trace dure environ 260 ms au total.

![Trace complète de la saga dans Jaeger](images/q6-jaeger-saga.png)

On y lit les 4 étapes de la saga, dans l'ordre, chacune passant par KrakenD avant d'arriver au service :

| Étape (handler) | Appel de l'orchestrateur | Span du service | Durée de l'étape |
|---|---|---|---|
| `CreateOrderHandler` | `POST /store-manager-api/orders` | `store-manager` → `create-order` | ≈ 86 ms |
| `DecreaseStockHandler` | `PUT /store-manager-api/stocks` | `store-manager` → `update-stock` | ≈ 42 ms |
| `CreatePaymentHandler` (lecture du total) | `GET /store-manager-api/orders/1` | `store-manager` → `get-order` | ≈ 6 ms |
| `CreatePaymentHandler` (paiement) | `POST /payments-api/payments` | `payments-api` → `create-payment` | ≈ 115 ms |

Tout est rattaché au span `saga-order`, créé dans l'orchestrateur, qui englobe toute la machine à états :

```python
# src/saga_orchestrator.py
@app.post('/saga/order')
def saga_order():
    """ Start order saga """
    with tracer.start_as_current_span("saga-order") as span:
        order_saga_controller = OrderSagaController()
        result = order_saga_controller.run(request)
        span.set_attribute("saga.order_id", result["order_id"])
        span.set_attribute("saga.status", result["status"])
```

Les appels HTTP sortants gardent le même identifiant de trace grâce à `RequestsInstrumentor`, qui ajoute l'en-tête `traceparent` à chaque requête. KrakenD le transmet aux services (`"input_headers": ["*"]`).

## Réponse

### Ce qui change pour le client

**Avec l'orchestrateur**, le client fait **une seule requête** (`POST /saga/order`) et reçoit un résultat global. C'est l'orchestrateur qui enchaîne les étapes et choisit la suivante selon le résultat de la précédente, grâce à la machine à états de `OrderSagaController` :

```python
# src/controllers/order_saga_controller.py
while self.current_saga_state is not OrderSagaState.END:
    if self.current_saga_state == OrderSagaState.START:
        self.current_saga_state = self.create_order_handler.run()     # POST /orders
    elif self.current_saga_state == OrderSagaState.ORDER_CREATED:
        self.current_saga_state = self.decrease_stock_handler.run()   # PUT /stocks
    elif self.current_saga_state == OrderSagaState.STOCK_DECREASED:
        self.current_saga_state = self.create_payment_handler.run()   # POST /payments
    elif self.current_saga_state == OrderSagaState.STOCK_INCREASED:
        self.current_saga_state = self.delete_order_handler.run()     # compensation : DELETE /orders/{id}
    ...
```

**Sans orchestrateur**, le client doit faire lui-même les 4 requêtes qu'on voit dans la trace Jaeger, dans le bon ordre, et décider quoi faire en cas d'échec :

```http
POST http://localhost:8080/store-manager-api/orders      → {"order_id": 1}
PUT  http://localhost:8080/store-manager-api/stocks      → retirer les articles
GET  http://localhost:8080/store-manager-api/orders/1    → lire le total_amount
POST http://localhost:8080/payments-api/payments         → créer la transaction
```

Si la 4ᵉ requête échoue, rien n'annule automatiquement les deux premières : la commande reste en base et le stock reste retiré.

### Appeler l'orchestrateur

**Avantages**
- **Cohérence des données.** Chaque handler a une méthode `rollback()`. Si la création du paiement échoue, `CreatePaymentHandler.rollback()` remet les articles en stock (`PUT /stocks` avec `"operation": "+"`), puis `DeleteOrderHandler` supprime la commande. Le système ne reste pas dans un état incohérent.
- **Un client simple.** Le client n'a pas besoin de connaître l'ordre des étapes, les adresses des services ni la façon de compenser une erreur.
- **La logique métier à un seul endroit.** Tout le déroulement d'une commande se lit dans une seule classe, au lieu d'être recopié dans chaque client (web, mobile…).
- **Une seule trace de bout en bout.** Dans Jaeger, on voit en un coup d'œil quelle étape a échoué ou a ralenti la saga. Ici, la création du paiement (≈ 115 ms) est l'étape la plus longue.

**Inconvénients**
- **Un intermédiaire de plus.** Chaque requête passe par un service supplémentaire, ce qui ajoute un saut réseau et de la latence.
- **Un point de défaillance unique.** Si l'orchestrateur tombe, plus aucune commande ne peut être créée.
- **L'état est seulement en mémoire.** Si l'orchestrateur plante au milieu d'une saga, il ne sait plus où il en était, et ne peut ni reprendre ni compenser.
- **Plus de couplage.** L'orchestrateur doit connaître les endpoints de tous les services : un changement d'API dans le Store Manager ou le Payments API oblige à le modifier aussi.
- **Des étapes séquentielles et synchrones.** Les 4 appels se font l'un après l'autre (on le voit dans la trace), donc la durée totale est la somme des durées. Le client attend toute la saga avant d'avoir sa réponse.

### Appeler directement les services

**Avantages**
- **Plus simple et plus rapide** pour une opération qui ne touche qu'un service (lire une commande, consulter un paiement) : moins de composants et un saut de moins.
- **Plus de flexibilité** : le client peut combiner les appels comme il veut.

**Inconvénients**
- **Risque d'incohérence.** Si une étape échoue au milieu, les étapes déjà faites restent en place, et c'est au client de les annuler.
- **La logique est dupliquée dans chaque client**, avec le risque que deux clients ne gèrent pas les erreurs de la même façon.
- **Le client est couplé à l'architecture interne** : il doit connaître tous les services et leur ordre d'appel.
- **Plus difficile à diagnostiquer** : chaque requête du client produit une trace séparée. Pour comprendre ce qui est arrivé à une commande, il faudrait recouper 4 traces à la main, au lieu d'une seule trace de 34 spans.

### En résumé

L'orchestrateur transforme plusieurs opérations indépendantes en **une seule transaction métier**, avec compensation en cas d'échec et une trace unique pour la suivre. On paie cette cohérence par un service de plus, de la latence et un point de défaillance unique. Les appels directs restent préférables pour les opérations simples qui ne touchent qu'un seul service.
