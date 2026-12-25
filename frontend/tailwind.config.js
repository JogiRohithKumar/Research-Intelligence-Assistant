/** @type {import('tailwindcss').Config} */
export default {
  content: [
    "./index.html",
    "./src/**/*.{js,jsx}",
  ],
  theme: {
    extend: {
      // Jet-black canvas and neutral smoke-gray surfaces.
      // Existing utility names are retained to keep every workspace view consistent.
      colors: {
        slate: {
          50: '#fafafa',
          100: '#f3f3f3',
          200: '#e5e5e5',
          300: '#d2d2d2',
          400: '#b1b1b1',
          500: '#979797',
          600: '#777777',
          700: '#3c3c3c',
          800: '#2a2a2a',
          850: '#202020',
          900: '#161616',
          950: '#0e0e0e',
        },
        // Former indigo accents become restrained cherry tones.
        // Red/rose, amber and emerald status palettes remain unchanged.
        indigo: {
          50: '#fdf4f6',
          100: '#fbe7eb',
          200: '#f5cbd4',
          300: '#efa6b5',
          400: '#e48b9d',
          500: '#bd3150',
          600: '#a62242',
          700: '#841b35',
          800: '#572735',
          900: '#361e26',
          950: '#25181c',
        },
      },
    },
  },
  plugins: [],
}
