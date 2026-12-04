# !/usr/bin/python
# coding=utf-8
"""Shader templates: a shading network saved as a template and rebuilt.

The root registers the public name (``mtk.ShaderTemplates``), so this package
declares none of its own and importing it loads nothing:

    _shader_templates -- ``ShaderTemplates``: the template store, save and
                         restore, as the Shader Templates panel calls them
    graph_collector -- ``GraphCollector``: a network captured as a
                       ``ptk.MaterialGraph`` document
    graph_restorer -- ``GraphRestorer``: a network built from one, and the
                      older form of a saved template read as one
"""
