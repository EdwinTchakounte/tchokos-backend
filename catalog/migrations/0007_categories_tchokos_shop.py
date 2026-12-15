from django.db import migrations


def forwards(apps, schema_editor):
    """Même nettoyage que 0006, pour les visuels des catégories."""
    Category = apps.get_model("catalog", "Category")
    Category.objects.filter(
        image_url__startswith="https://tchokos.shop/images/"
    ).update(image_url="")


class Migration(migrations.Migration):
    dependencies = [("catalog", "0006_images_tchokos_shop")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
