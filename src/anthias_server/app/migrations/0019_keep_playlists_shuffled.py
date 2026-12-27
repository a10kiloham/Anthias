from django.db import migrations


def forwards(apps, schema_editor):
    """Keep a shuffled screen shuffled.

    Until now the device's "Shuffle playlist" setting mixed every slot
    of every playlist together. From here on it shuffles the rows of
    Enabled, and each playlist has a switch of its own (0018). On a
    screen that has the setting on, switch every playlist on as well,
    so what is inside a playlist goes on playing in a random order and
    does not fall back to the order it is listed in.

    The setting lives in anthias.conf. If it cannot be read, nothing
    is changed: the operator can press the buttons.
    """
    try:
        from anthias_server.settings import settings

        device_shuffles = bool(settings["shuffle_playlist"])
    except Exception:
        device_shuffles = False
    if not device_shuffles:
        return
    Playlist = apps.get_model("anthias_app", "Playlist")
    Playlist.objects.filter(is_default=False).update(shuffle=True)


class Migration(migrations.Migration):

    dependencies = [
        ("anthias_app", "0018_playlist_shuffle"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
