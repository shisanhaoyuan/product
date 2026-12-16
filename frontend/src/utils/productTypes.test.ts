import { expect, it } from 'vitest';
import { filterProductTypes } from './productTypes';

const options = [
  { category: 'Furniture', group: 'Bedroom Furniture', name: 'Nightstands', description: 'Bedside tables' },
  { category: 'Furniture', group: 'Living Room Furniture', name: 'Coffee Tables', description: 'Occasional tables' },
  { category: 'Home', group: 'Kitchen', name: 'Dinnerware Sets', description: 'Tableware' },
];

it('filters live keywords case-insensitively across type, category, group, and description', () => {
  expect(filterProductTypes(options, 'night')).toEqual([options[0]]);
  expect(filterProductTypes(options, 'BEDROOM')).toEqual([options[0]]);
  expect(filterProductTypes(options, '  bedside tables  ')).toEqual([options[0]]);
  expect(filterProductTypes(options, 'furniture')).toEqual(options.slice(0, 2));
  expect(filterProductTypes(options, 'does-not-exist')).toEqual([]);
  expect(filterProductTypes(options, '   ')).toEqual(options);
});
