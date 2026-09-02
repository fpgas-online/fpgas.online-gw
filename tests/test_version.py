import fpgas_online_gw


def test_version_attr():
    assert isinstance(fpgas_online_gw.__version__, str)
    assert fpgas_online_gw.__version__
