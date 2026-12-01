"""Catálogo inicial de rubros (lo carga `manage.py seed_rubros`)."""

CATALOGO_RUBROS = [
    {
        'nombre': 'Ropa y calzado',
        'descripcion': 'Remeras, pantalones, zapatillas, ropa de niños',
        'icono': 'shirt',
        'es_generalista': False,
        'palabras_clave': [
            'remera', 'camisa', 'pantalon', 'jean', 'buzo', 'campera', 'zapatilla',
            'championes', 'calzado', 'vestido', 'pollera', 'medias', 'talle',
            'ropa', 'camiseta', 'short', 'zapato', 'bota', 'sandalia', 'abrigo',
        ],
    },
    {
        'nombre': 'Almacén y supermercado',
        'descripcion': 'Comestibles, bebidas, limpieza',
        'icono': 'shopping-basket',
        'es_generalista': True,
        'palabras_clave': [
            'arroz', 'fideos', 'aceite', 'harina', 'azucar', 'yerba', 'leche', 'pan',
            'galletitas', 'gaseosa', 'agua', 'detergente', 'lavandina', 'papel higienico',
            'comestibles', 'limpieza', 'cafe', 'sal',
        ],
    },
    {
        'nombre': 'Bazar y regalería',
        'descripcion': 'Vajilla, cotillón, regalos',
        'icono': 'gift',
        'es_generalista': True,
        'palabras_clave': [
            'vajilla', 'plato', 'vaso', 'taza', 'cubiertos', 'cotillon', 'regalo',
            'globo', 'olla', 'sarten', 'termo', 'mate', 'bazar', 'tupper',
        ],
    },
    {
        'nombre': 'Ferretería',
        'descripcion': 'Herramientas, tornillos, pinturas',
        'icono': 'hammer',
        'es_generalista': False,
        'palabras_clave': [
            'martillo', 'destornillador', 'tornillo', 'clavo', 'taladro', 'pintura',
            'pincel', 'rodillo', 'llave', 'candado', 'cerradura', 'herramienta',
            'tuerca', 'bulon', 'amoladora', 'serrucho', 'cinta', 'silicona', 'masilla',
        ],
    },
    {
        'nombre': 'Materiales de construcción',
        'descripcion': 'Arena, portland, ladrillos, sanitaria',
        'icono': 'brick-wall',
        'es_generalista': False,
        'palabras_clave': [
            'arena', 'portland', 'cemento', 'ladrillo', 'hierro', 'cal', 'pedregullo',
            'sanitaria', 'cano', 'inodoro', 'grifo', 'ceramica', 'porcelanato', 'bloque',
            'tanque', 'membrana', 'yeso',
        ],
    },
    {
        'nombre': 'Electricidad e iluminación',
        'descripcion': 'Cables, lámparas, enchufes',
        'icono': 'plug-zap',
        'es_generalista': False,
        'palabras_clave': [
            'cable', 'lampara', 'foco', 'led', 'enchufe', 'tomacorriente', 'llave termica',
            'termica', 'interruptor', 'zapatilla electrica', 'alargue', 'luminaria',
            'bombilla', 'tubo', 'electrico',
        ],
    },
    {
        'nombre': 'Celulares y electrónica',
        'descripcion': 'Cargadores, auriculares, accesorios',
        'icono': 'smartphone',
        'es_generalista': False,
        'palabras_clave': [
            'celular', 'cargador', 'auricular', 'funda', 'protector', 'cable usb',
            'bateria externa', 'parlante', 'smartphone', 'iphone', 'samsung', 'tablet',
            'smartwatch', 'pendrive', 'memoria',
        ],
    },
    {
        'nombre': 'Informática',
        'descripcion': 'Notebooks, impresoras, cartuchos',
        'icono': 'laptop',
        'es_generalista': False,
        'palabras_clave': [
            'notebook', 'laptop', 'computadora', 'pc', 'impresora', 'cartucho', 'toner',
            'teclado', 'mouse', 'monitor', 'router', 'disco', 'ssd', 'ram', 'webcam',
        ],
    },
    {
        'nombre': 'Electrodomésticos',
        'descripcion': 'Heladeras, lavarropas, microondas',
        'icono': 'refrigerator',
        'es_generalista': False,
        'palabras_clave': [
            'heladera', 'lavarropas', 'microondas', 'cocina', 'horno', 'aire acondicionado',
            'ventilador', 'estufa', 'licuadora', 'batidora', 'tostadora', 'plancha',
            'aspiradora', 'freezer', 'televisor', 'tv', 'calefon', 'termotanque',
        ],
    },
    {
        'nombre': 'Farmacia y perfumería',
        'descripcion': 'Medicamentos de venta libre, higiene',
        'icono': 'pill',
        'es_generalista': False,
        'palabras_clave': [
            'paracetamol', 'ibuprofeno', 'medicamento', 'remedio', 'pastilla', 'jarabe',
            'curita', 'alcohol', 'shampoo', 'desodorante', 'jabon', 'pañales', 'panales',
            'termometro', 'tensiometro', 'vitamina', 'crema', 'perfume',
        ],
    },
    {
        'nombre': 'Repuestos de auto y moto',
        'descripcion': 'Baterías, cubiertas, filtros, aceites',
        'icono': 'car',
        'es_generalista': False,
        'palabras_clave': [
            'bateria', 'cubierta', 'neumatico', 'filtro', 'aceite motor', 'pastillas de freno',
            'bujia', 'amortiguador', 'correa', 'escobilla', 'auto', 'moto', 'casco',
            'repuesto', 'lubricante', 'radiador', 'embrague',
        ],
    },
    {
        'nombre': 'Bicicletería',
        'descripcion': 'Bicis, cámaras, repuestos',
        'icono': 'bike',
        'es_generalista': False,
        'palabras_clave': [
            'bici', 'bicicleta', 'camara', 'rodado', 'cadena', 'pedal', 'manubrio',
            'asiento', 'inflador', 'candado bici', 'mountain bike', 'rueda',
        ],
    },
    {
        'nombre': 'Hogar y deco',
        'descripcion': 'Muebles, colchones, textiles',
        'icono': 'sofa',
        'es_generalista': False,
        'palabras_clave': [
            'mueble', 'sillon', 'sofa', 'mesa', 'silla', 'colchon', 'almohada', 'sabana',
            'cortina', 'alfombra', 'cuadro', 'espejo', 'cama', 'placard', 'ropero',
            'toalla', 'edredon', 'decoracion', 'estante',
        ],
    },
    {
        'nombre': 'Jardín y vivero',
        'descripcion': 'Plantas, macetas, fertilizantes',
        'icono': 'sprout',
        'es_generalista': False,
        'palabras_clave': [
            'planta', 'maceta', 'fertilizante', 'tierra', 'semilla', 'cesped', 'poda',
            'manguera', 'riego', 'abono', 'jardin', 'vivero', 'flores', 'arbol', 'cortadora',
        ],
    },
    {
        'nombre': 'Mascotas',
        'descripcion': 'Alimento, accesorios, veterinaria',
        'icono': 'paw-print',
        'es_generalista': False,
        'palabras_clave': [
            'perro', 'gato', 'mascota', 'alimento balanceado', 'balanceado', 'correa perro',
            'collar', 'arena sanitaria', 'pecera', 'acuario', 'pelota perro', 'veterinaria',
            'antipulgas', 'cucha',
        ],
    },
    {
        'nombre': 'Librería y papelería',
        'descripcion': 'Útiles, fotocopias, libros',
        'icono': 'book-open',
        'es_generalista': False,
        'palabras_clave': [
            'cuaderno', 'lapiz', 'lapicera', 'libro', 'mochila escolar', 'carpeta', 'hoja',
            'resma', 'fotocopia', 'utiles', 'goma', 'regla', 'marcador', 'papeleria',
            'libreria', 'agenda', 'tijera',
        ],
    },
    {
        'nombre': 'Juguetería',
        'descripcion': 'Juguetes, juegos de mesa',
        'icono': 'toy-brick',
        'es_generalista': False,
        'palabras_clave': [
            'juguete', 'muneca', 'lego', 'rompecabezas', 'juego de mesa', 'peluche',
            'auto a control', 'pelota', 'didactico', 'puzzle', 'bloques', 'jugueteria',
        ],
    },
    {
        'nombre': 'Deportes',
        'descripcion': 'Indumentaria y equipamiento deportivo',
        'icono': 'dumbbell',
        'es_generalista': False,
        'palabras_clave': [
            'pesas', 'mancuerna', 'pelota de futbol', 'raqueta', 'camiseta deportiva',
            'guantes', 'colchoneta', 'bicicleta fija', 'proteina', 'gimnasio', 'futbol',
            'basquetbol', 'natacion', 'deporte', 'canilleras', 'botines',
        ],
    },
    {
        'nombre': 'Belleza y cuidado personal',
        'descripcion': 'Cosmética, peluquería',
        'icono': 'sparkles',
        'es_generalista': False,
        'palabras_clave': [
            'maquillaje', 'labial', 'esmalte', 'tintura', 'secador', 'planchita', 'cosmetica',
            'peluqueria', 'perfumeria', 'base', 'rimel', 'crema facial', 'serum', 'peine',
            'cepillo', 'depilacion',
        ],
    },
    {
        'nombre': 'Comida y bebidas preparadas',
        'descripcion': 'Rotisería, panadería, bebidas',
        'icono': 'utensils',
        'es_generalista': False,
        'palabras_clave': [
            'pizza', 'empanada', 'milanesa', 'torta', 'pasteleria', 'panaderia', 'rotiseria',
            'chivito', 'hamburguesa', 'sandwich', 'helado', 'cerveza', 'vino', 'menu',
            'vianda', 'bizcochos', 'facturas',
        ],
    },
    {
        'nombre': 'Otros',
        'descripcion': 'Lo que no encaja en ningún rubro',
        'icono': 'package',
        'es_generalista': False,
        'palabras_clave': [],
    },
]
