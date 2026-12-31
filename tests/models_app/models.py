from django.db import models


class Order(models.Model):
    id = models.UUIDField(primary_key=True)
    quantity = models.PositiveIntegerField()

    class Meta:
        app_label = 'models_app'

    def __str__(self) -> str:
        return f'order {self.id}'


class Product(models.Model):
    stock = models.IntegerField()

    class Meta:
        app_label = 'models_app'

    def __str__(self) -> str:
        return f'product {self.pk}'
