"""
Handler: create payment transaction
SPDX - License - Identifier: LGPL - 3.0 - or -later
Auteurs : Gabriel C. Ullmann, Fabio Petrillo, 2025
"""
import config
import requests
from handlers.handler import Handler
from order_saga_state import OrderSagaState

class CreatePaymentHandler(Handler):
    """ Handle the creation of a payment transaction for a given order. Trigger rollback of previous steps in case of failure. """

    def __init__(self, order_id, order_data):
        """ Constructor method """
        self.order_id = order_id
        self.order_data = order_data
        self.total_amount = 0
        self.payment_id = 0
        super().__init__()

    def run(self):
        """Call payment microservice to generate payment transaction"""
        try:
            # 1) Lire la commande (via KrakenD) pour obtenir le total_amount calculé par le Store Manager
            response = requests.get(f'{config.API_GATEWAY_URL}/store-manager-api/orders/{self.order_id}')
            order = response.json() if response.ok else {}
            if not order or 'total_amount' not in order:
                self.logger.error(f"CreatePayment a échoué : commande {self.order_id} introuvable ({response.status_code} - {response.text})")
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
                self.logger.debug(f"Paiement {self.payment_id} créé pour la commande {self.order_id} ({self.total_amount} $)")
                self.logger.debug("Transition d'état: CreatePayment -> PAYMENT_CREATED")
                return OrderSagaState.PAYMENT_CREATED
            else:
                self.logger.error(f"CreatePayment a échoué : {response.status_code} - {response.text}")
                return self.rollback()

        except Exception as e:
            self.logger.error("CreatePayment a échoué : " + str(e))
            return self.rollback()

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
                self.logger.error(f"La remise en stock de la commande {self.order_id} a échoué : {response.status_code} - {response.text}")
        except Exception as e:
            self.logger.error(f"La remise en stock de la commande {self.order_id} a échoué : " + str(e))

        # Même si la compensation échoue, on passe à l'état suivant (pas de rollback sur les rollbacks)
        self.logger.debug("Transition d'état: CreatePaymentFailure -> STOCK_INCREASED")
        return OrderSagaState.STOCK_INCREASED