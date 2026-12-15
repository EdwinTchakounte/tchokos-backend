from django.db import migrations


def forwards(apps, schema_editor):
    """Retire les visuels https://tchokos.shop/images/shoe-N.png, qui n'existent plus.

    Sans URL, le site affiche son visuel neutre « Tchokos » au lieu d'une image
    cassée. Les vraies photos se téléversent dans l'administration.
    """
    Product = apps.get_model("catalog", "Product")
    Product.objects.filter(
        image_url__startswith="https://tchokos.shop/images/"
    ).update(image_url="")


class Migration(migrations.Migration):
    dependencies = [("catalog", "0005_productimage_image_url_alter_productimage_image")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
